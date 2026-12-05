import type { ReactNode } from 'react'
import { runStatusParts } from '../lib/progress'
import { cx } from '../lib/cx'
import type { StepDoc } from '../types'
import { RunProgressCard } from './RunProgressCard'
import { HoverPreview } from './HoverPreview'
import styles from './RunStatus.module.css'

/**
 * A run's status at the right of its card head: how much of it has finished as a percentage, how
 * many of its invocations are running (`43% · 3 running`, so a run held back by a low concurrency
 * limit shows it), and words for what is wrong: `14 failed` (or `261 of 381 failed` once failures
 * are common), `3 stopped`. A run with work queued shows the running count even at zero.
 * A finished run says `done`. The percentage (or the word in its place) and running count
 * together open a hover card with the details (`RunProgressCard`); the failed
 * count is a button listing the card's failed invocations alone, and every invocation again
 * (`onToggleFailed`, pressed while `failedOnly`). Nothing for a node that was not run.
 */
export function RunStatus({ step, failedOnly, onToggleFailed }: { step: StepDoc; failedOnly: boolean; onToggleFailed: () => void }) {
  const { counts, activity } = step.progress
  if (counts === null || activity === null) return null
  const failedButton = (text: string) => (
    <button
      className={cx(styles.failedCount, failedOnly && styles.isOn)}
      aria-pressed={failedOnly}
      onClick={(event) => {
        event.stopPropagation()
        onToggleFailed()
      }}
      title={failedOnly ? 'list every invocation again' : 'list the failed invocations and their errors'}
    >
      {text}
    </button>
  )

  const text = runStatusParts(counts)
  const lead = text.lead.endsWith('%') ? <span className={styles.percent}>{text.lead}</span> : text.lead
  const rest: ReactNode[] = []
  if (text.failed !== null) rest.push(failedButton(text.failed))
  if (text.stopped !== null) rest.push(text.stopped)

  return (
    <span className={styles.status}>
      <HoverPreview className={styles.card} side="bottom" align="end" collisionPadding={8}
        trigger={<span className={styles.hit} tabIndex={0}>{lead}{text.running !== null && ` · ${text.running}`}</span>}>
        <RunProgressCard step={step} />
      </HoverPreview>
      {rest.map((part, index) => (
        <span key={index}>
          {' · '}
          {part}
        </span>
      ))}
    </span>
  )
}
