/**
 * Announce launches and explicit coding-agent view requests. Automatic launches follow only
 * from an empty root workflow with auto-advance on. Other launches offer a persistent Show
 * action. A sequence of automatic switches shares one toast and one return destination;
 * manual navigation ends the sequence. JobNavigation owns destinations through loading.
 */
import { useEffect, useRef } from 'react'
import { Rocket, RotateCw } from 'lucide-react'
import { toast } from 'sonner'
import { onViewerEvent, type JobEvent } from '../api/events'
import { autoAdvanceOn } from './autoAdvance'
import { canAutoAdvance, type JobDestination, type JobNavigation } from './jobNavigation'
import { freshPageView } from './urlState'
import { useStableCallback } from './store'

const SWITCHED_MS = 8_000

interface OpenToast {
  readonly id: string
  readonly before: JobDestination
  offered: string | null
}

let toasts = 0

/** Follow launches using the requested destination, even before its data has loaded.
 *  `shown` identifies the loaded job so its outstanding offer can be dismissed. */
export function useFollowLaunches(navigation: JobNavigation, shown: string | null): void {
  const open = useRef<OpenToast | null>(null)
  const closed = (id: string) => () => {
    if (open.current?.id === id) open.current = null
  }
  const dismiss = useStableCallback(() => {
    if (open.current === null) return
    toast.dismiss(open.current.id)
    open.current = null
  })

  useEffect(() => {
    let manual = navigation.get().manual
    const unsubscribe = navigation.subscribe(() => {
      const next = navigation.get().manual
      if (manual !== next) dismiss()
      manual = next
    })
    return () => { unsubscribe(); dismiss() }
  }, [navigation, dismiss])

  useEffect(() => {
    if (shown !== null && open.current?.offered === shown) dismiss()
  }, [shown, dismiss])

  const hear = useStableCallback((launch: JobEvent) => {
    const current = navigation.get()
    const fragment = launch.fragment
    const explicit = fragment !== undefined
    if (launch.jobId === current.target.job) {
      if (explicit) navigation.requestView(launch.jobId, fragment)
      return
    }
    const switches = explicit || (autoAdvanceOn() && canAutoAdvance(current))
    const notice = open.current ??= {
      id: `launch-${++toasts}`, before: navigation.capture(), offered: null,
    }
    const { id, before } = notice
    notice.offered = switches ? null : launch.jobId
    const close = closed(id)
    const Icon = launch.resumed ? RotateCw : Rocket
    const common = {
      id,
      icon: explicit ? undefined : <Icon size={14} aria-hidden />,
      onDismiss: close,
      onAutoClose: close,
    }
    const show = () => navigation.open({
      job: launch.jobId, opening: freshPageView(navigation.get().view.flowchartMode),
    }, false)
    if (!switches) {
      toast(launch.resumed ? 'a job was resumed' : 'a new job was launched', {
        ...common,
        description: <><code>{launch.workflowName}</code> · this tab stays on the job you picked</>,
        action: { label: 'show', onClick: () => { close(); show() } },
        duration: Infinity,
      })
      return
    }
    if (explicit) navigation.requestView(launch.jobId, fragment)
    else show()
    toast(explicit ? 'showing what your coding agent opened' : `showing the ${launch.resumed ? 'resumed' : 'new'} job`, {
      ...common,
      description: explicit
        ? <>this tab switched to <code>{launch.workflowName}</code></>
        : <><code>{launch.workflowName}</code> was just {launch.resumed ? 'resumed' : 'launched'}, so this tab switched to it</>,
      action: before.job !== null && before.job !== launch.jobId
        ? { label: 'go back', onClick: () => { close(); navigation.open(before) } }
        : undefined,
      duration: SWITCHED_MS,
    })
  })

  useEffect(() => onViewerEvent(event => {
    if (event.type === 'job') hear(event)
  }), [hear])
}
