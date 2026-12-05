/**
 * The requested job and its view, including while data is loading. A target owns its opening
 * snapshot for its whole lifetime; mounted views report updates against that target. Manual
 * navigation starts a new launch sequence. All history writes go through `UrlWriter`.
 */
import { viewerConfig } from '../config'
import { Store } from './store'
import { freshPageView, pageViewFrom, parseUrlState, snapshotState, type PageView, type ViewState } from './urlState'
import { UrlWriter } from './urlWriter'

export interface JobDestination {
  readonly job: string | null
  readonly opening: PageView
}

export interface JobTarget extends JobDestination {
  readonly key: number
}

export interface ViewRequest {
  readonly fragment: string
}

interface NavigationState {
  readonly target: JobTarget
  readonly view: ViewState
  readonly pending: boolean
  readonly request: ViewRequest | null
  readonly manual: number
}

function fromLocation(): JobDestination {
  const job = viewerConfig().framedJob?.id ?? parseUrlState(window.location.hash).state.job
  return {
    job,
    opening: pageViewFrom(job ?? '', window.location.hash, window.history.state, window.innerHeight)
      ?? freshPageView(false),
  }
}

// Unique across mounted viewers so unnamed-job lookups never reuse another opening's cache key.
let targets = 0

function at(destination: JobDestination, manual: number): NavigationState {
  return {
    target: { ...destination, key: ++targets },
    view: destination.opening.view,
    pending: destination.opening.pending !== null,
    request: null,
    manual,
  }
}

/** Whether switching jobs preserves the user's place. Pending links and explicit view requests
 *  must finish before the mounted view can establish that it is at an empty root workflow. */
export function canAutoAdvance({ view, pending, request }: NavigationState): boolean {
  return !pending && request === null && view.depth === 0 && view.pageView === null
    && view.columns.every(column => column.panels.length === 0)
    && Object.keys(view.slice).length === 0
}

export class JobNavigation extends Store<NavigationState> {
  private readonly writer = new UrlWriter()

  constructor() {
    super(at(fromLocation(), 0))
  }

  /** Open a destination. Manual choices end the preceding sequence of launch notifications. */
  open(destination: JobDestination, manual = true): void {
    const current = this.get()
    this.set(at(destination, current.manual + Number(manual)))
  }

  /** Pick a job from the menu. Picking the current job keeps its view. */
  pick(job: string): void {
    const current = this.get()
    if (job === current.target.job) this.set({ ...current, manual: current.manual + 1 })
    else this.open({ job, opening: freshPageView(false) })
  }

  /** Read a back, forward, or edited-link destination before any of its data loads. */
  popped = (): void => {
    this.writer.popped()
    this.open(fromLocation())
  }

  /** Pin a link naming no job to the newest one, and name loaded jobs in the URL. */
  loaded(target: JobTarget, job: string): void {
    const current = this.get()
    if (current.target !== target) return
    if (target.job === null) this.set({ ...current, target: { ...target, job } })
    this.writer.showJob(job)
  }

  /** The current view as a destination for a toast's way back. */
  capture(): JobDestination {
    const { target, view, pending } = this.get()
    return {
      job: target.job,
      opening: pending ? target.opening : {
        view, check: false, pending: null, implied: false, problems: [],
      },
    }
  }

  /** Explicit coding-agent requests open even when automatic following is off. Same-job
   *  requests keep the mounted view so its existing panels can stay beside the requested ones. */
  requestView(job: string, fragment: string): void {
    const current = this.get()
    const next = current.target.job === job ? current
      : at({ job, opening: freshPageView(false) }, current.manual)
    this.set({ ...next, request: { fragment } })
  }

  /** Claim a request once, including when React replays mount effects. The resulting view
   *  stays pending until the next render reports what the request opened. */
  consumeRequest(target: JobTarget, request: ViewRequest): boolean {
    const current = this.get()
    if (current.target !== target || current.request !== request) return false
    this.set({ ...current, request: null, pending: true })
    return true
  }

  /** Report the mounted target's view. A late report from a previous target is ignored. */
  report(target: JobTarget, view: ViewState, pending: boolean, hash: string, pathname: string): void {
    const current = this.get()
    if (current.target !== target || current.request !== null) return
    this.set({ ...current, view, pending })
    if (!pending && target.job !== null)
      this.writer.show(target.job, pathname, hash, snapshotState(target.job, view))
  }

  dispose = (): void => this.writer.dispose()
}
