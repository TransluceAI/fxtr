// @vitest-environment jsdom
import { act, useRef } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useScrollAnchor } from '../src/lib/scrollAnchor'

/** The scroller's height, and the heights of the trace's cards, top to bottom, which the tests
 *  change as a card's table loads. */
const CLIENT_HEIGHT = 400
let heights: Record<string, number>
let scrollTop = 0
let resized = () => {}
let host: HTMLDivElement
let root: Root
let hold: ReturnType<typeof useScrollAnchor>

function Trace() {
  const scroller = useRef<HTMLDivElement>(null)
  const cards = useRef<HTMLDivElement>(null)
  hold = useScrollAnchor(scroller, cards)
  return (
    <div ref={scroller} data-scroller>
      <div>
        <div ref={cards}>
          <div data-card-id="a" />
          <div data-card-id="b" />
          <div data-card-id="c" />
          {/* The return card of a level that returned a step's output: a row with no id. */}
          <div data-return-card />
        </div>
      </div>
    </div>
  )
}

const scroller = () => host.querySelector<HTMLElement>('[data-scroller]')!
const row = (name: string) => host.querySelector<HTMLElement>(name === 'return' ? '[data-return-card]' : `[data-card-id="${name}"]`)!
const names = ['a', 'b', 'c', 'return']
const contentHeight = () => names.reduce((sum, name) => sum + heights[name]!, 0)
/** Where a card starts in the trace, whatever is scrolled. */
const contentTop = (name: string) => names.slice(0, names.indexOf(name)).reduce((sum, other) => sum + heights[other]!, 0)
/** Where a card is on screen: px below the scroller's top. */
const onScreen = (name: string) => contentTop(name) - scrollTop
/** A browser clamps a scroll position to what there is to scroll. */
const scrollToTop = (top: number) => {
  scrollTop = Math.max(0, Math.min(top, contentHeight() - CLIENT_HEIGHT))
}

/** A card changes height, as its table loads, and the browser reports the resize. */
function resize(name: string, height: number) {
  heights[name] = height
  act(() => resized())
}

beforeEach(async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { resized = callback }
    observe() {}
    disconnect() { resized = () => {} }
  })
  vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(CLIENT_HEIGHT)
  vi.spyOn(Element.prototype, 'scrollTop', 'get').mockImplementation(() => scrollTop)
  vi.spyOn(Element.prototype, 'scrollTop', 'set').mockImplementation(scrollToTop)
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const name = this.hasAttribute('data-return-card') ? 'return' : this.getAttribute('data-card-id')
    const top = name === null ? 0 : onScreen(name)
    return { top, bottom: top + (name === null ? CLIENT_HEIGHT : heights[name]!) } as DOMRect
  })
  heights = { a: 300, b: 300, c: 300, return: 50 }
  scrollTop = 0
  resized = () => {}
  // In the document: a held card that has left it is let be.
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  await act(async () => root.render(<Trace />))
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('holds a card where it is on screen while the cards above it change height', () => {
  scrollToTop(100)
  hold('b')
  expect(onScreen('b')).toBe(200)
  resize('a', 380)
  expect(onScreen('b')).toBe(200)
  resize('a', 250)
  expect(onScreen('b')).toBe(200)
})

it('holds the first card whose top is on screen when none is named', () => {
  scrollToTop(100)
  hold()
  resize('a', 350)
  expect(onScreen('b')).toBe(200)
})

it('holds a card jumped to at its margin, getting it there as the trace grows', () => {
  // The jump, made before the cards' tables load: the trace is too short to bring c to the top.
  scrollToTop(contentTop('c') - 12)
  expect(onScreen('c')).toBe(50)
  hold(row('c'), 12)
  // A card above it loads: c stays, where a scroller left alone would let it be pushed down.
  resize('a', 400)
  expect(onScreen('c')).toBe(50)
  // The trace grows below it: c can go further up, to its margin and no further.
  resize('return', 500)
  expect(onScreen('c')).toBe(12)
  resize('b', 450)
  expect(onScreen('c')).toBe(12)
})

it('holds the last card in view as the cards above it grow, though it cannot reach the margin', () => {
  scrollToTop(contentTop('return') - 12)
  expect(onScreen('return')).toBe(350)
  // The return card's row has no id: it is held as the element it is.
  hold(row('return'), 12)
  resize('b', 500)
  resize('c', 420)
  expect(onScreen('return')).toBe(350)
  expect(onScreen('return') + heights.return!).toBeLessThanOrEqual(CLIENT_HEIGHT)
})

it('lets go when the trace is scrolled by hand, and when another card is held', () => {
  scrollToTop(100)
  hold('b')
  act(() => { scroller().dispatchEvent(new Event('wheel')) })
  resize('a', 380)
  expect(onScreen('b')).toBe(280)
  // Another card held: the first no longer pulls the trace back to itself.
  hold('b')
  hold(row('c'), 12)
  resize('return', 600)
  expect(onScreen('c')).toBe(12)
})

it('holds nothing for a card the trace does not have', () => {
  scrollToTop(100)
  hold('missing')
  resize('a', 380)
  expect(scrollTop).toBe(100)
})
