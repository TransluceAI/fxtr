import { createContext, useContext } from 'react'

/**
 * How a view shows a workflow invocation's level in the trace (the center), by its pathname: what
 * a workflow invocation's panel opens, and what double-clicking a workflow's row in a card's
 * invocations table does. `open` can also name a card of that level (a step's name) to go to once
 * the level is shown, as a link's `card=` does. `shown` is the pathname of the level on screen.
 * Provided by `JobView`.
 */
export interface LevelOpener {
  open: (pathname: string, card?: string) => void
  shown: string
}

export const OpenLevelContext = createContext<LevelOpener | null>(null)

/** The level opener, or null outside `JobView` (a test). */
export function useLevelOpener(): LevelOpener | null {
  return useContext(OpenLevelContext)
}
