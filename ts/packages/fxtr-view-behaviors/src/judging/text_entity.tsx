// A `TextEntity` (a rubric, a judge's instructions) as text to read: its markdown headings, rules,
// bold, italics and code set as such, and the lines of a paragraph wrapped by hand joined, so it
// reflows to the pane's width. A line that starts a line of its own in markdown (a list item, a
// quote, an indented line, a line after a hard break) keeps its line break. A fenced code block is
// set as code. A text that is all JSON, such as a model's JSON answer, is set as indented JSON.
// Everything else stays as written.

import { useMemo, type ReactNode } from "react";
import { unwrap, useEntity, type EntityID, type EntityPanelProps } from "fxtr-view";
import { formatJsonToRead, parseJsonObjectOrList } from "fxtr-view-kit/json_text";
import shared from "../behaviors.module.css";
import { countLabel } from "../entities";
import { languageOfFence, type Language } from "../highlight";
import { CodeLines } from "../messages";
import styles from "./judging.module.css";
import type { TextEntityData } from "./types";

const HEADING = /^(#{1,6})\s+(.*)$/;
const RULE = /^\s*(-{3,}|\*{3,}|_{3,})\s*$/;
const INLINE = /\*\*([^*\n]+)\*\*|`([^`\n]+)`|\*([^*\s][^*\n]*)\*/g;
// A line that starts a line of its own: indented, a list item, or a quote.
const MARKDOWN_BLOCK_START = /^(?: {2,}|\t|\s*(?:[-*+]|\d+[.)])\s|\s*>)/;
const FENCE = /^\s*```/;

/** Text with `**bold**`, `*italics*` and `` `code` `` set as such. */
function inline(text: string): ReactNode[] {
  const parts: ReactNode[] = [];
  let at = 0;
  for (const match of text.matchAll(INLINE)) {
    if (match.index > at) parts.push(text.slice(at, match.index));
    parts.push(
      match[1] !== undefined ? <strong key={match.index}>{match[1]}</strong>
        : match[2] !== undefined ? <code key={match.index}>{match[2]}</code>
        : <em key={match.index}>{match[3]}</em>,
    );
    at = match.index + match[0].length;
  }
  if (at < text.length) parts.push(text.slice(at));
  return parts;
}

/** The lines of a run with each line wrapped by hand joined to the one before it: a non-empty
 *  line that does not start a line of its own, after a non-empty line that does not end in a hard
 *  break (two spaces), outside a fenced code block. */
export function joinHardWrappedLines(lines: readonly string[]): string[] {
  const joined: string[] = [];
  let fenced = false;
  for (const line of lines) {
    const fence = FENCE.test(line);
    const previous = joined.at(-1);
    const wrapped = !fenced && !fence && previous !== undefined && previous.trim() !== "" && line.trim() !== ""
      && !MARKDOWN_BLOCK_START.test(line) && !FENCE.test(previous) && !/ {2}$/.test(previous);
    // The joined line keeps its own end, so a hard break at its end still counts.
    if (wrapped) joined[joined.length - 1] = `${previous.trimEnd()} ${line.trimStart()}`;
    else joined.push(line);
    if (fence) fenced = !fenced;
  }
  return joined;
}

/** Text as blocks to read: headings, rules, fenced code, and the runs of lines between them. A
 *  text that is all JSON (`parseJsonObjectOrList`) is one block of indented JSON (`formatJsonToRead`). JSON,
 *  and a fenced block whose info string names a language, are highlighted (`CodeLines`). A code block scrolls
 *  inside a box of fixed height. */
export function TextBody({ text }: { text: string }) {
  const json = useMemo(() => parseJsonObjectOrList(text), [text]);
  if (json !== undefined) {
    return <div className={styles["text"]}><pre className={styles["code"]}><CodeLines text={formatJsonToRead(json)} language="json" /></pre></div>;
  }
  const blocks: ReactNode[] = [];
  let run: string[] = [];
  // The lines of the fenced code block being read, or null outside one, and the language its info
  // string names (```` ```python ````).
  let code: string[] | null = null;
  let language: Language | null = null;
  const flush = () => {
    const body = joinHardWrappedLines(run).join("\n").replace(/^\n+|\n+$/g, "");
    if (body !== "") blocks.push(<p key={blocks.length}>{inline(body)}</p>);
    run = [];
  };
  const flushCode = (lines: string[]) => blocks.push(
    <pre className={styles["code"]} key={blocks.length}><CodeLines text={lines.join("\n")} language={language} /></pre>,
  );
  for (const line of text.split("\n")) {
    if (FENCE.test(line)) {
      if (code === null) {
        flush();
        code = [];
        language = languageOfFence(line.replace(/^\s*```/, ""));
      } else {
        flushCode(code);
        code = null;
      }
      continue;
    }
    if (code !== null) {
      code.push(line);
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      flush();
      blocks.push(<h3 key={blocks.length} data-level={heading[1]!.length}>{inline(heading[2]!)}</h3>);
    } else if (RULE.test(line)) {
      flush();
      blocks.push(<hr key={blocks.length} />);
    } else run.push(line);
  }
  // A fence that is never closed runs to the end of the text.
  if (code !== null) flushCode(code);
  flush();
  return <div className={styles["text"]}>{blocks}</div>;
}

/** A `TextEntity` in a panel, as the conversation views draw an entity: a header with its kind
 *  and how many lines it has, then its text, to read. */
export function TextPanel({ id }: EntityPanelProps) {
  const entity = unwrap(useEntity(id as EntityID<TextEntityData>));
  return (
    <section className={shared["panel"]} aria-label="Text">
      <header className={shared["header"]}>
        <span className={shared["kind"]}>TextEntity</span>
        <span className={shared["muted"]}>{countLabel(entity.text.split("\n").length, "line")}</span>
      </header>
      <TextBody text={entity.text} />
    </section>
  );
}
