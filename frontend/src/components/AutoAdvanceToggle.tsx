import { Info } from 'lucide-react'
import { setAutoAdvance, useAutoAdvance } from '../lib/autoAdvance'
import { cx } from '../lib/cx'
import { HoverPreview } from './HoverPreview'
import styles from './AutoAdvanceToggle.module.css'

/**
 * The auto-advance row at the foot of the rail: turn on or off whether a tab switches to each job
 * a launcher announces (`lib/autoAdvance.ts`). Hovering its name shows the rule for when a tab
 * switches (`lib/launches.tsx`).
 */
export function AutoAdvanceToggle() {
  const on = useAutoAdvance()
  return (
    <div className={styles.row}>
      <HoverPreview
        side="right"
        align="end"
        className={cx('popover', styles.rule)}
        trigger={
          <span className={styles.name} tabIndex={0}>
            auto-advance
            <Info size={11} aria-hidden />
          </span>
        }
      >
        <AutoAdvanceRule />
      </HoverPreview>
      <div className={styles.choices} role="group" aria-label="Auto-advance">
        {[true, false].map((choice) => (
          <button
            key={String(choice)}
            aria-pressed={on === choice}
            title={choice ? 'Automatically show new or resumed jobs' : 'Notify me without switching jobs'}
            onClick={() => setAutoAdvance(choice)}
          >
            {choice ? 'on' : 'off'}
          </button>
        ))}
      </div>
    </div>
  )
}

/** The rule for when a tab switches to a launched job, in words. */
export function AutoAdvanceRule() {
  return (
    <div>
      <p>Auto-advance to new jobs when viewing the root workflow with no selected panels or slices.</p>
    </div>
  )
}
