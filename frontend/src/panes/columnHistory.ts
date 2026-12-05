/** The panel layout and its recently closed layouts change in one reducer. Ordinary edits, and
 *  leaving the level, discard closed layouts; keyboard closes retain them, and reopening restores
 *  one at a time. Keeping both here lets React replay pending edits and keyboard actions in order. */
import { closeBrowsing, closeLastBrowsing, type Columns } from './columns'

export interface ColumnHistory {
  columns: Columns
  /** The layout before each keyboard close, latest last. */
  closed: readonly Columns[]
}

export type ColumnAction =
  | { type: 'change'; change: (columns: Columns) => Columns }
  | { type: 'leaveLevel' | 'closeLast' | 'closeAll' | 'reopen' }

export function columnHistory(state: ColumnHistory, action: ColumnAction): ColumnHistory {
  if (action.type === 'change') {
    const columns = action.change(state.columns)
    return columns === state.columns ? state : { columns, closed: [] }
  }
  // The closed layouts belong to the level left, so `]` does not reopen them at the next one.
  if (action.type === 'leaveLevel') return { columns: closeBrowsing(state.columns), closed: [] }
  if (action.type === 'reopen') {
    const columns = state.closed.at(-1)
    return columns === undefined ? state : { columns, closed: state.closed.slice(0, -1) }
  }
  const columns = action.type === 'closeLast' ? closeLastBrowsing(state.columns) : closeBrowsing(state.columns)
  return columns === state.columns ? state : { columns, closed: [...state.closed, state.columns] }
}
