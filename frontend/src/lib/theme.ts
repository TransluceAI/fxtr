/**
 * The colour theme: the system's light or dark preference, or one picked through
 * ThemeToggle at the foot of the rail. A pick is `data-theme` on <html>, which tokens.css turns
 * into a `color-scheme`.
 *
 * A local viewer keeps the pick in localStorage; `public/assets/theme.js`, loaded by index.html,
 * applies the kept pick before the first paint. A viewer framed by a hub has no storage, so the
 * page around it keeps the pick (`ViewerConfig.keepTheme`) and sends it with the frame's
 * configuration, which arrives before the viewer first renders (hosted.ts).
 */

import type { ViewerTheme } from 'fxtr-view-shell-util/hosted'
import { viewerConfig } from '../config'

export type Theme = ViewerTheme

/** Also read by public/assets/theme.js. */
const STORAGE_KEY = 'fxtr-theme'

/** The theme in effect. */
export function currentTheme(): Theme {
  const picked = document.documentElement.dataset.theme
  return picked === 'light' || picked === 'dark' ? picked : 'system'
}

/** Apply a theme to this page without keeping it. */
export function applyTheme(theme: Theme): void {
  const root = document.documentElement
  if (theme === 'system') delete root.dataset.theme
  else root.dataset.theme = theme
}

/** Apply a theme and keep it for later visits. */
export function setTheme(theme: Theme): void {
  applyTheme(theme)
  const keep = viewerConfig().keepTheme
  if (keep !== null) {
    keep(theme)
    return
  }
  try {
    if (theme === 'system') localStorage.removeItem(STORAGE_KEY)
    else localStorage.setItem(STORAGE_KEY, theme)
  } catch {
    // Storage can be unavailable (a private window, blocked site data); the pick then lasts for
    // this page only.
  }
}
