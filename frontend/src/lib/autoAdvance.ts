/**
 * Auto-advance: whether a tab switches to each job that a launcher announces (`lib/launches.tsx`
 * has the rule for when it switches). The setting is kept in localStorage, so every tab of the
 * browser shares it. It is on until someone turns it off in the rail (`AutoAdvanceToggle`).
 */

import { useEffect, useState } from 'react'

const STORAGE_KEY = 'fxtr-auto-advance'

/** The setting in this page when storage is unavailable (a private window, blocked site data). */
let fallback = true

/** Whether auto-advance is on. Each call reads storage, so a change in another tab applies here. */
export function autoAdvanceOn(): boolean {
  try {
    return localStorage.getItem(STORAGE_KEY) !== 'off'
  } catch {
    return fallback
  }
}

/** Turn auto-advance on or off, for every tab of the browser. */
export function setAutoAdvance(on: boolean): void {
  fallback = on
  try {
    if (on) localStorage.removeItem(STORAGE_KEY)
    else localStorage.setItem(STORAGE_KEY, 'off')
  } catch {
    // Storage is unavailable; the setting then lasts for this page only.
  }
  window.dispatchEvent(new Event(CHANGED))
}

/** The event this page sends when it changes the setting. Another tab's change arrives as a
 *  `storage` event. */
const CHANGED = 'fxtr-auto-advance'

/** The setting, current as this tab or another changes it. */
export function useAutoAdvance(): boolean {
  const [on, setOn] = useState(autoAdvanceOn)
  useEffect(() => {
    const read = () => setOn(autoAdvanceOn())
    window.addEventListener(CHANGED, read)
    window.addEventListener('storage', read)
    return () => {
      window.removeEventListener(CHANGED, read)
      window.removeEventListener('storage', read)
    }
  }, [])
  return on
}
