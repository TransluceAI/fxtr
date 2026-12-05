// @vitest-environment jsdom
import {act} from 'react'
import {createRoot} from 'react-dom/client'
import {afterEach, beforeEach, expect, it, vi} from 'vitest'
import {dispatchRegistry} from 'fxtr-view-shell-util'
import {buildLevel} from '../src/model/level'
import {parseRel} from '../src/panes/address'
import {TRACE} from '../src/panes/columns'
import {ColumnsView} from '../src/panes/ColumnsView'
import {useColumns, type Center, type ColumnsState} from '../src/panes/useColumns'
import type {Catalog} from '../src/panes/resolve'
import {inProgress, overviewOf} from './fixtures'

const level = buildLevel('job', overviewOf(inProgress()))
const catalog: Catalog = {root: 'root', registry: dispatchRegistry([]), level: () => ({status: 'ready', level})}
const center: Center = {address: {view: 'trace', location: {root: 'step', steps: [], path: []}}, keys: {}}

let host: HTMLDivElement
let root: ReturnType<typeof createRoot>
let state: ColumnsState
let frames: FrameRequestCallback[]
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('matchMedia', () => ({matches: true}))
  vi.stubGlobal('CSS', {escape: (text: string) => text})
  // jsdom computes no padding, which the panels' heights are read against, and no overflow but the
  // element's own style.
  vi.stubGlobal('getComputedStyle', (element: HTMLElement) =>
    ({paddingTop: '0px', paddingBottom: '0px', overflowX: element.style?.overflowX ?? ''}))
  frames = []
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => frames.push(callback))
  vi.stubGlobal('cancelAnimationFrame', () => {})
  host = document.createElement('div')
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('slides the columns on a sideways scroll, once a frame, without rendering any panel again', async () => {
  const rendered = vi.fn()
  const Panel = ({id}: {id: string}) => {
    rendered(id)
    return <span>{id}</span>
  }
  const slides: number[] = []
  const onSlide = (slide: number) => {
    slides.push(slide)
  }
  function Harness() {
    state = useColumns({}, catalog, center)
    return <ColumnsView state={state} onSlide={onSlide} renderPanel={(panel) => <Panel id={panel.id} />} />
  }
  await act(async () => root.render(<Harness />))
  await act(async () => state.follow({rel: parseRel('(/roll)').rel, params: {}}, TRACE))
  await act(async () => state.follow({rel: parseRel('(/grade)').rel, params: {}}, TRACE, {pin: true}))
  rendered.mockClear()
  const frame = host.querySelector<HTMLElement>('[style*="left"]')!
  const wheel = (deltaX: number) => frame.dispatchEvent(new WheelEvent('wheel', {deltaX, cancelable: true, bubbles: true}))
  await act(async () => {
    wheel(30)
    wheel(20)
  })
  expect(frames).toHaveLength(1)
  await act(async () => frames.shift()!(0))
  expect(frame.style.left).toBe('-50px')
  expect(slides.at(-1)).toBe(50)
  expect(rendered).not.toHaveBeenCalled()
})

it('scrolls a box in a panel that scrolls sideways before sliding the columns, a gesture at a time', async () => {
  function Harness() {
    state = useColumns({}, catalog, center)
    return <ColumnsView state={state} onSlide={() => {}} renderPanel={(panel) => (
      <div data-wide={panel.id} style={{overflowX: 'auto'}}><span>{panel.id}</span></div>
    )} />
  }
  await act(async () => root.render(<Harness />))
  await act(async () => state.follow({rel: parseRel('(/roll)').rel, params: {}}, TRACE))
  await act(async () => state.follow({rel: parseRel('(/grade)').rel, params: {}}, TRACE, {pin: true}))
  const frame = host.querySelector<HTMLElement>('[style*="left"]')!
  // A box 400px wide holding 1000px, scrolled to its start.
  const box = host.querySelector<HTMLElement>('[data-wide]')!
  Object.defineProperty(box, 'scrollWidth', {value: 1000})
  Object.defineProperty(box, 'clientWidth', {value: 400})
  box.scrollLeft = 0
  const now = vi.spyOn(Date, 'now')
  /** A wheel event over the box at `time` ms; whether something took it from the browser. */
  const wheel = (deltaX: number, time: number) => {
    now.mockReturnValue(time)
    return !box.dispatchEvent(new WheelEvent('wheel', {deltaX, cancelable: true, bubbles: true}))
  }
  const slideBy = async () => {
    await act(async () => frames.shift()!(0))
    return frame.style.left
  }

  // The box can scroll right: the browser scrolls it, all through the gesture, past its end too.
  expect(wheel(30, 1000)).toBe(false)
  box.scrollLeft = 600
  expect(wheel(30, 1100)).toBe(false)
  expect(frames).toHaveLength(0)
  // A new gesture, with the box at its end: the columns slide, and keep sliding through the
  // gesture although the box could scroll back left.
  expect(wheel(30, 2000)).toBe(true)
  expect(await slideBy()).toBe('-30px')
  expect(wheel(-10, 2100)).toBe(true)
  expect(await slideBy()).toBe('-20px')
  // A new gesture leftwards scrolls the box again.
  expect(wheel(-10, 3000)).toBe(false)
  expect(frames).toHaveLength(0)

  // A wheel event something in a panel already took slides nothing.
  box.addEventListener('wheel', (event) => event.preventDefault())
  box.scrollLeft = 600
  wheel(30, 4000)
  expect(frames).toHaveLength(0)
})

it.each(['panel', 'columns'] as const)('keeps a gesture with the %s when its dominant axis changes', async (owner) => {
  function Harness() {
    state = useColumns({}, catalog, center)
    return <ColumnsView state={state} onSlide={() => {}} renderPanel={() => (
      <div data-wide style={{overflowX: 'auto'}}>Wide content</div>
    )} />
  }
  await act(async () => root.render(<Harness />))
  await act(async () => state.follow({rel: parseRel('(/roll)').rel, params: {}}, TRACE))
  await act(async () => state.follow({rel: parseRel('(/grade)').rel, params: {}}, TRACE, {pin: true}))
  const frame = host.querySelector<HTMLElement>('[style*="left"]')!
  const box = host.querySelector<HTMLElement>('[data-wide]')!
  Object.defineProperty(box, 'scrollWidth', {value: 1000})
  Object.defineProperty(box, 'clientWidth', {value: 400})
  const wheel = (target: Element, deltaX: number, deltaY: number, timeStamp: number) => {
    const event = new WheelEvent('wheel', {deltaX, deltaY, cancelable: true, bubbles: true})
    Object.defineProperty(event, 'timeStamp', {value: timeStamp})
    target.dispatchEvent(event)
    return event.defaultPrevented
  }
  const flushSlide = async () => {
    expect(frames).toHaveLength(1)
    await act(async () => frames.shift()!(0))
  }
  const columns = owner === 'columns'
  expect(wheel(columns ? frame : box, 30, 0, 1000)).toBe(columns)
  if (columns) await flushSlide()
  else box.scrollLeft = 600

  // Vertical movement keeps the gesture alive without sliding the columns. The panel's box
  // reaches its edge, or comes under the pointer during a columns gesture.
  for (const time of [1100, 1200, 1300]) expect(wheel(box, 1, 30, time)).toBe(false)
  expect(frames).toHaveLength(0)
  expect(wheel(box, 30, 0, 1400)).toBe(columns)
  if (columns) await flushSlide()
  expect(frames).toHaveLength(0)
  expect(frame.style.left).toBe(columns ? '-60px' : '0px')

  // After the wheel rests, the box's current room decides who takes the next gesture.
  expect(wheel(box, 30, 0, 1800)).toBe(!columns)
  if (!columns) await flushSlide()
  expect(frames).toHaveLength(0)
  expect(frame.style.left).toBe(columns ? '-60px' : '-30px')
})
