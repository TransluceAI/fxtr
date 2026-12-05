import { Info } from 'lucide-react'
import { viewerConfig } from '../config'
import { AutoAdvanceToggle } from './AutoAdvanceToggle'
import { ThemeToggle } from './ThemeToggle'
import styles from './ViewerSettings.module.css'

/**
 * The foot of the rail. It shows the configured notice and details action, if they are set, then
 * the auto-advance row and the theme row. A hub sets the notice and the action for the job that it
 * frames (`hosted.ts`), and gives no events, so it has no auto-advance row. A local viewer sets no
 * notice or action.
 */
export function ViewerSettings() {
  const { notice, detailsAction, eventsUrl } = viewerConfig()
  return (
    <div className={styles.foot}>
      {notice && (
        <p className={styles.notice} role="note" title={notice.detail}>
          {notice.text}
        </p>
      )}
      {detailsAction && (
        <button className={styles.details} onClick={detailsAction.run}>
          <Info size={12} />
          <span>{detailsAction.label}</span>
        </button>
      )}
      {eventsUrl !== null && <AutoAdvanceToggle />}
      <ThemeToggle />
    </div>
  )
}
