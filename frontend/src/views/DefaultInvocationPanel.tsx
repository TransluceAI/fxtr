import { Suspense, useState, type ReactNode } from 'react'
import { ChevronRight } from 'lucide-react'
import { unwrap, useInvocation, type EntityID, type InvocationRecord, type Spawn } from 'fxtr-view'
import { fetchOutputPage, useQuery } from '../api/browse'
import { retryAndReset, useLevel } from '../api/live'
import { ErrorBoundary } from '../components/ErrorBoundary'
import { InvocationProvenance, InvocationStatusLine } from '../components/InvocationInfo'
import { ProgressLine } from '../components/ProgressLine'
import { StateGlyph } from '../components/StateGlyph'
import { StepPinPreview } from '../components/StepPreview'
import { Loading, Problem } from '../components/Status'
import { isLive, runStateOf, runStatusWords } from '../lib/progress'
import { structFields, typeLabel } from '../model/schema'
import { cx } from '../lib/cx'
import { useLevelOpener } from '../lib/openLevel'
import type { SchemaJson } from '../types'
import { EntityPanel } from './EntityPanel'
import styles from './DefaultInvocationPanel.module.css'

/** How a node's panel shows an invocation's values: the way the panels of its record's parts
 *  (`.output`, `.inputs.<name>`) at the same params show them. */
export interface InvocationValues {
  /** The output's type at a glance, and in full. */
  outputType: { label: string; full: string }
  /** The schema of one of the output's values, sketched while the invocation has none. */
  outputSchema: SchemaJson
  /** The output, once the invocation completed. */
  output: ReactNode
  /** An input's type at a glance, when its source is known. */
  inputType: (name: string) => string | null
  /** An input's value; null to show the input's entity. */
  input: (name: string) => ReactNode | null
}

/**
 * The built-in view of an invocation opened in a pane, when no renderer is chosen, top to bottom:
 *
 * - its status line (`InvocationStatusLine`), and its provenance under it as fine print
 *   (`InvocationProvenance`);
 * - its inputs by argument name, each a row (its type and row count) that expands to the value;
 * - for a workflow, the runs its body made, each as its card draws it (`Runs`): its state glyph, its
 *   name, which goes to its card in the trace, how far it has got, and its progress line while work
 *   is left;
 * - its output, last since it is the longest: the value (through `values`, or its result's
 *   entity); while it is queued or running, a step's live preview, else a sketch of its shape from
 *   the output's schema; its error when it failed; and under the error, or in the output's place
 *   when it stopped without one, the last preview a step published.
 *
 * The pane's head names the invocation and its keys, so the body does not.
 */
export function DefaultInvocationPanel({ spawn, values }: { spawn: Spawn; values?: InvocationValues }) {
  return (
    <ErrorBoundary fallback={(error, reset) => <Problem error={error} onRetry={() => retryAndReset(reset)} />}>
      <Suspense fallback={<Loading what="loading invocation…" />}>
        <Body spawn={spawn} values={values} />
      </Suspense>
    </ErrorBoundary>
  )
}

function Body({ spawn, values }: { spawn: Spawn; values: InvocationValues | undefined }) {
  const record = unwrap(useInvocation(spawn.ref))
  const inputs = Object.entries(record.inputs)
  return (
    <div className={styles.panel}>
      <div className={styles.about}>
        <InvocationStatusLine spawn={spawn} />
        <InvocationProvenance spawn={spawn} />
        {spawn.ref.kind === 'workflow' && <OpenWorkflowTrace pathname={spawn.ref.pathname} />}
      </div>
      {inputs.length > 0 && (
        <section className={styles.section}>
          <h3 className={styles.heading}>Inputs</h3>
          <div className={styles.inputs}>
            {inputs.map(([name, id]) => <InputRow key={name} name={name} id={id} values={values} />)}
          </div>
        </section>
      )}
      {spawn.ref.kind === 'workflow' && record.children.length > 0 && (
        <Runs jobId={spawn.ref.jobId} pathname={spawn.ref.pathname} />
      )}
      <section className={styles.section}>
        <h3 className={styles.heading}>
          Output
          {values && <span className={styles.type} title={values.outputType.full}>{values.outputType.label}</span>}
        </h3>
        <OutputBody spawn={spawn} record={record} values={values} />
      </section>
    </div>
  )
}

/**
 * A workflow invocation's runs, read from its level as the trace's cards are, and drawn as the cards
 * draw them: the state glyph (none once done), the run's name, how far it has got
 * (`runStatusWords`), and its progress line while more than one invocation has work left. The name
 * goes to the run's card in the trace, showing the workflow's level first when the trace shows
 * another.
 */
function Runs({ jobId, pathname }: { jobId: string; pathname: string }) {
  const level = useLevel(jobId, pathname)
  const opener = useLevelOpener()
  const runs = level.steps.filter((step) => step.progress.counts !== null)
  if (runs.length === 0) return null
  return (
    <section className={styles.section}>
      <h3 className={styles.heading}>Runs</h3>
      <ul className={styles.runs}>
        {runs.map((step) => {
          const counts = step.progress.counts!
          const showsLine = counts.total > 1 && counts.done + counts.failed < counts.total
          return (
            <li key={step.id} className={styles.run}>
              <StateGlyph glyph={step.progress.glyph} counts={counts} spin reserve />
              {opener ? (
                <button className={styles.runName} onClick={() => opener.open(pathname, step.name)}
                  title={`${step.method ?? step.name} · go to its card in the trace`}>
                  {step.name}
                </button>
              ) : (
                <span className={styles.runName}>{step.name}</span>
              )}
              <span className={cx(styles.runStatus, step.progress.glyph.failed && styles.isFailed)}>
                {runStatusWords(counts)}
              </span>
              {showsLine && <ProgressLine counts={counts} className={styles.runLine} />}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

/** A workflow invocation's button showing its level in the trace; none while the trace shows it. */
function OpenWorkflowTrace({ pathname }: { pathname: string }) {
  const opener = useLevelOpener()
  if (!opener || opener.shown === pathname) return null
  return (
    <button className={styles.openTrace} onClick={() => opener.open(pathname)} title="show this invocation's steps in the trace">
      Open workflow trace
    </button>
  )
}

function OutputBody({ spawn, record, values }: { spawn: Spawn; record: InvocationRecord; values: InvocationValues | undefined }) {
  const state = runStateOf(record.state)
  const step = spawn.ref.kind === 'step' ? spawn.ref : null
  if (state === 'failed')
    return (
      <>
        <div className={styles.error}>{record.error ? `${record.error.typeName}: ${record.error.message}` : 'failed'}</div>
        {step && <StepPinPreview jobId={step.jobId} cacheKey={step.cacheKey} live={false} />}
      </>
    )
  if (isLive(state)) {
    const sketch = <Sketch schema={values?.outputSchema ?? null} />
    // A running step's latest preview stands in for its output until it has one.
    if (step) return <StepPinPreview jobId={step.jobId} cacheKey={step.cacheKey} live fallback={sketch} />
    return sketch
  }
  if (record.output === null) {
    const none = <span className="detail-none">no output: it stopped before it finished</span>
    // A step stopped part-way (the job was cancelled, or its process died) keeps the last preview
    // it published, which is all there is of its output.
    if (step) return <StepPinPreview jobId={step.jobId} cacheKey={step.cacheKey} live={false} fallback={none} />
    return none
  }
  return <>{values ? values.output : <EntityPanel cid={record.output.cid} />}</>
}

/** The shape of a value not there yet: a placeholder per field of a struct, or one for anything
 *  else. */
function Sketch({ schema }: { schema: SchemaJson | null }) {
  const fields = schema === null ? null : structFields(schema)
  if (fields === null) return <div className={styles.sketch}><span className={styles.bar} /></div>
  return (
    <dl className={cx(styles.sketch, 'kv kv-args')}>
      {Object.keys(fields).map((name) => (
        <div key={name} className="kv-pair">
          <dt>{name}</dt>
          <dd><span className={styles.bar} /></dd>
        </div>
      ))}
    </dl>
  )
}

/** How many rows an array has, from its first page: `1 row`, `5 rows`, or `2+ rows` when the
 *  server does not count them. */
function rowCount({ total, rows, hasMore }: { total: number | null; rows: readonly unknown[]; hasMore: boolean }): string {
  if (total === null && hasMore) return `${rows.length + 1}+ rows`
  const count = total ?? rows.length
  return `${count} ${count === 1 ? 'row' : 'rows'}`
}

/** One input: its name, type and how many rows the invocation was given on a line (the input's
 *  cid on hover), expanding to its value. Its type is `values`', else its array's own. */
function InputRow({ name, id, values }: { name: string; id: EntityID; values: InvocationValues | undefined }) {
  const [open, setOpen] = useState(false)
  // The input is an array entity: one row of it says its type and how many rows it has.
  const query = useQuery(JSON.stringify(['input-head', id.cid]),
    (signal) => fetchOutputPage({ cid: id.cid }, { offset: 0, first: 1 }, signal))
  const page = query.value
  const type = values?.inputType(name) ?? (page?.type ? typeLabel(page.type) : null)
  return (
    <div className={styles.input}>
      <button className={styles.inputHead} aria-expanded={open} onClick={() => setOpen(!open)}>
        <ChevronRight size={12} className={cx(styles.chevron, open && styles.isOpen)} aria-hidden />
        <span className={styles.inputName}>{name}</span>
        {type && <span className={styles.type}>{type}</span>}
        <span className={styles.summary} title={id.cid}>
          {query.error ? 'rows unavailable' : page ? rowCount(page) : '…'}
        </span>
      </button>
      {open && <div className={styles.inputValue}>{values?.input(name) ?? <EntityPanel cid={id.cid} />}</div>}
    </div>
  )
}
