import { useEffect, useState, type SyntheticEvent } from 'react'
import { KIND_ICON_STROKE, OPEN_LEVEL_ICON } from '../lib/kindIcons'
import { Store, useStoreSelector } from '../lib/store'
import type { TableRow } from '../types'
import { HoverPreview } from './HoverPreview'
import type { LeadingColumn, RowInvocation } from './TablePanel'
import { cx } from '../lib/cx'
import styles from './WorkflowTraceColumn.module.css'

interface Interaction {
  hovered: string | null
  focused: string | null
  dismissed: string | null
}

/**
 * A mapped workflow's trace buttons. The caller supplies the same invocation lookup used by its
 * row status and navigation. The hovered cell takes precedence over the focused button; leaving
 * it restores the focused preview. Dismissal hides the preview until another enter or focus.
 * Only the cells subscribe to interaction state, so moving the pointer does not render the grid.
 * Returns no column when `open` is null.
 */
export function useWorkflowTraceColumn({ rows, name, invocationOf, open }: {
  rows: readonly TableRow[]
  name: string
  invocationOf: RowInvocation['of']
  open: ((pathname: string) => void) | null
}): LeadingColumn | undefined {
  const [interaction] = useState(() => new Store<Interaction>({ hovered: null, focused: null, dismissed: null }))
  if (!open) return undefined
  const levels = new Map(rows.map((row) => {
    const invocation = invocationOf(row)
    return [row.id, invocation === undefined ? undefined : invocation?.childPathname ?? null]
  }))
  const counts = new Map<string, number>()
  for (const level of levels.values()) if (level) counts.set(level, (counts.get(level) ?? 0) + 1)
  return {
    width: 30,
    header: <span className={styles.header} title="each invocation's steps in the trace">
      <OPEN_LEVEL_ICON size={11} strokeWidth={KIND_ICON_STROKE} aria-hidden />
    </span>,
    cell: (row) => <WorkflowTraceCell row={row} name={name} levels={levels} counts={counts}
      interaction={interaction} onOpen={open} />,
  }
}

/** Cancel Radix's delayed trigger events. The whole cell controls activation; the hover card
 *  still reports Escape and outside-click dismissal through `onOpenChange`. */
const preventTriggerActivation = (event: SyntheticEvent) => event.preventDefault()

function WorkflowTraceCell({ row, name, levels, counts, interaction, onOpen }: {
  row: TableRow
  name: string
  levels: ReadonlyMap<string, string | null | undefined>
  counts: ReadonlyMap<string, number>
  interaction: Store<Interaction>
  onOpen: (pathname: string) => void
}) {
  const level = levels.get(row.id)
  const count = level ? counts.get(level) ?? 0 : 0
  const previewed = useStoreSelector(interaction, (state) =>
    (state.hovered ?? state.focused) === row.id && state.dismissed !== row.id)
  const lit = useStoreSelector(interaction, (state) =>
    !!level && level === levels.get(state.hovered ?? state.focused ?? ''))
  const leave = (source: 'hovered' | 'focused') => interaction.update((state) =>
    state[source] === row.id ? { ...state, [source]: null } : state)
  const enter = (source: 'hovered' | 'focused') => interaction.update((state) =>
    ({ ...state, [source]: row.id, dismissed: null }))
  useEffect(() => () => {
    // Paging, switching modes, or hiding rows removes the corresponding interaction too.
    interaction.update((state) => ({
      hovered: state.hovered === row.id ? null : state.hovered,
      focused: state.focused === row.id ? null : state.focused,
      dismissed: state.dismissed === row.id ? null : state.dismissed,
    }))
  }, [interaction, row.id])
  const rowKeys = row.key.map(String).join(', ')
  return (
    <td className={styles.cell} onMouseEnter={() => enter('hovered')} onMouseLeave={() => leave('hovered')}>
      <HoverPreview open={previewed && level !== undefined}
        onOpenChange={(open) => { if (!open) interaction.update((state) => ({ ...state, dismissed: row.id })) }}
        side="top" align="start" collisionPadding={8} className={cx('popover', styles.levelCard)}
        trigger={
          <button type="button" className={styles.levelButton} disabled={!level} data-level-lit={lit ? '' : undefined}
            aria-label={`Open the workflow trace of ${name}${rowKeys ? ` at ${rowKeys}` : ''}`}
            onPointerEnter={preventTriggerActivation} onPointerLeave={preventTriggerActivation}
            onFocus={(event) => { preventTriggerActivation(event); enter('focused') }}
            onBlur={(event) => { preventTriggerActivation(event); leave('focused') }}
            onClick={(event) => {
              event.stopPropagation()
              if (level) onOpen(level)
            }}
            onDoubleClick={(event) => event.stopPropagation()}>
            <OPEN_LEVEL_ICON size={13} strokeWidth={KIND_ICON_STROKE} aria-hidden />
          </button>
        }>
        <div className={styles.levelCardHead}>{level ? 'Open workflow trace' : 'Workflow not started yet'}</div>
        {count > 1 && <div className={styles.levelCardNote}>{count} rows on this page come from this invocation.</div>}
      </HoverPreview>
    </td>
  )
}
