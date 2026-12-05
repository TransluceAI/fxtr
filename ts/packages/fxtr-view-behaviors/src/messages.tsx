import styles from "./behaviors.module.css";
import { createContext, Fragment, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { isDataMap, type DataMap, type DataValue } from "fxtr-view";
import { scrollIntoPane } from "fxtr-view-kit";
import { formatJsonToRead, parseJsonObjectOrList } from "fxtr-view-kit/json_text";
import { highlightLines, languageOfArgument, languageOfFence, type SyntaxToken, type Language } from "./highlight";
import { displayMathAt, hasMath, inlineMathPieces, mathMarkup } from "./math";
import { MODEL_RESPONSE, readReasoning, type ContentData, type MessageData, type MetadataEntries, type ToolContent, type TurnData } from "./types";

export function Metadata({ value, label = "Metadata" }: { value: DataMap; label?: string }) {
  if (Object.keys(value).length === 0) return null;
  return (
    <details className={styles["details"]}>
      <summary>{label}</summary>
      <pre>{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}

/** Tagged metadata entries, each shown under its type tag. */
export function MetadataList({ entries, label }: { entries: MetadataEntries; label: string }) {
  if (entries.length === 0) return null;
  return (
    <details className={styles["details"]}>
      <summary>{label}</summary>
      {entries.map(({ $type, ...fields }, index) => (
        <div key={index}>
          <div className={styles["muted"]}>{$type}</div>
          <pre>{JSON.stringify(fields, null, 2)}</pre>
        </div>
      ))}
    </details>
  );
}

/** The lines of a text, each with its number among the text's non-empty lines (null for an empty
 *  line), counting on from `start`. A message's lines are numbered through its text blocks in
 *  order; a judge cites a line by that number. */
export function textLines(text: string, start = 0): { readonly text: string; readonly line: number | null }[] {
  let next = start;
  return text.split("\n").map((line) => ({ text: line, line: NOT_PYTHON_WHITESPACE.test(line) ? next++ : null }));
}

/** Matches a character that Python's `str.strip()` keeps, so a line holding one is not empty to
 *  behaviors. JavaScript's `\s` differs from Python's whitespace in a few characters: Python also
 *  strips U+001C to U+001F and U+0085, and keeps U+FEFF. */
const NOT_PYTHON_WHITESPACE = /[^\s\x1c-\x1f\x85]|\ufeff/u;

/** Where `anchor` starts in `text`, at every match, including matches that overlap. */
function matches(text: string, anchor: string): number[] {
  const found: number[] = [];
  for (let at = text.indexOf(anchor); at !== -1; at = text.indexOf(anchor, at + 1)) found.push(at);
  return found;
}

/** A character of a word or a number, as behaviors' `_WORD_CHARACTER` matches one. */
const WORD_CHARACTER = /[A-Za-z0-9_]/;

/** The one match of `anchor` among `found` in `line`, or null when there is not one, as
 *  behaviors' `_only_match` picks it. When there is more than one match, a match that cuts no
 *  word or number at either end wins, if it is the only such match: `print('epoch 1` is not
 *  the start of `print('epoch 10`. */
function onlyMatch(line: string, anchor: string, found: readonly number[]): number | null {
  if (found.length === 1) return found[0]!;
  const isWord = (character: string | undefined) => character !== undefined && WORD_CHARACTER.test(character);
  const cuts = (at: number) => (at > 0 && isWord(anchor[0]) && isWord(line[at - 1]))
    || (isWord(anchor[anchor.length - 1]) && isWord(line[at + anchor.length]));
  const whole = found.filter((at) => !cuts(at));
  return whole.length === 1 ? whole[0]! : null;
}

/** The part of a picked line to highlight, as `[from, to]` indices into `line`.
 *
 *  Without anchors (`anchors` is null), it is the whole line. With anchors, as behaviors'
 *  `_anchors_problem` checks them:
 *  - In the first picked line, the part starts where the start anchor starts.
 *  - In the last picked line, the part ends where the end anchor ends. When the first line is also
 *    the last, only the end anchor's matches that end at or after the start anchor's end count.
 *  - Lines between them are whole.
 *  - An empty start anchor is the start of the first line, and an empty end anchor is the end of
 *    the last line. The validator accepts one only where the line has no other anchor at that
 *    edge; the view does not check this.
 *
 *  An anchor must match once only (`onlyMatch`). When one does not, the whole line is
 *  highlighted. */
export function anchoredRange(line: string, lineNumber: number, picked: readonly [number, number],
  anchors: readonly [string, string] | null): [number, number] {
  const whole: [number, number] = [0, line.length];
  if (anchors === null) return whole;
  const [start, end] = anchors;
  let from = 0;
  let to = line.length;
  let startEnd: number | null = null;
  if (lineNumber === picked[0] && start !== "") {
    const at = onlyMatch(line, start, matches(line, start));
    if (at === null) return whole;
    from = at;
    startEnd = from + start.length;
  }
  if (lineNumber === picked[1] && end !== "") {
    const at = onlyMatch(line, end, matches(line, end).filter((at) => startEnd === null || at + end.length >= startEnd));
    if (at === null) return whole;
    to = at + end.length;
  }
  return [from, to];
}

/** One line, its pieces in their colours.
 *
 *  With `mark`, the pieces are cut where the marked span `[mark.from, mark.to)` starts and ends.
 *  The pieces inside the span go to `mark.wrap`, which puts them in one `mark` element. So a cited
 *  span keeps its colours.
 *
 *  Args:
 *    pieces: The line's pieces (`SyntaxToken`s), or the whole line as one piece with no colour.
 *    mark: The span of the line to mark, in indices into the line, and how to wrap it. */
function renderLine(pieces: readonly SyntaxToken[], mark?: { from: number; to: number; wrap: (inside: ReactNode[]) => ReactNode }): ReactNode[] {
  const from = mark?.from ?? 0;
  const to = mark?.to ?? 0;
  const before: ReactNode[] = [];
  const inside: ReactNode[] = [];
  const after: ReactNode[] = [];
  let at = 0;
  pieces.forEach((piece, index) => {
    const end = at + piece.content.length;
    const cuts = [at, Math.min(Math.max(from, at), end), Math.min(Math.max(to, at), end), end];
    [before, inside, after].forEach((part, which) => {
      const text = piece.content.slice(cuts[which]! - at, cuts[which + 1]! - at);
      if (text === "") return;
      const coloured = Object.keys(piece.style).length > 0;
      part.push(coloured ? <span className={styles["syntaxToken"]} style={piece.style} key={`${index}-${which}`}>{text}</span> : text);
    });
    at = end;
  });
  return inside.length === 0 || mark === undefined ? [...before, ...after] : [...before, mark.wrap(inside), ...after];
}

/** The lines of a text, with the lines `picked` (first and last, by number) in a `mark`. With
 *  `anchors`, only the anchored part of the first and last picked lines is in the `mark`
 *  (`anchoredRange`). Each `mark` has `data-line`, and `Messages` scrolls to the first. With
 *  `tokens` (`highlightLines`), each line is drawn in its colours, inside a mark too. */
function markedLines(text: string, start: number, picked: readonly [number, number] | null,
  anchors: readonly [string, string] | null = null, tokens: readonly (readonly SyntaxToken[])[] | null = null) {
  const lines = textLines(text, start);
  return lines.map(({ text: line, line: number }, index) => {
    const end = index < lines.length - 1 ? "\n" : "";
    const pieces = tokens?.[index] ?? [{ content: line, style: {} }];
    const isPicked = picked !== null && number !== null && picked[0] <= number && number <= picked[1];
    if (!isPicked) return <Fragment key={index}>{renderLine(pieces)}{end}</Fragment>;
    const [from, to] = anchoredRange(line, number, picked, anchors);
    const whole = from === 0 && to === line.length;
    return (
      <Fragment key={index}>
        {renderLine(pieces, {
          from,
          to,
          wrap: (inside) => <mark className={styles["picked"]} data-line={number} key="mark">{inside}{whole ? end : ""}</mark>,
        })}
        {whole ? "" : end}
      </Fragment>
    );
  });
}

/** `text` as lines of code: highlighted when its `language` is known, with the lines `picked`
 *  marked as `markedLines` marks them. Shiki runs once for each text and language. */
export function CodeLines({ text, language, start = 0, picked = null, anchors = null }: {
  text: string;
  language: Language | null;
  start?: number;
  picked?: readonly [number, number] | null;
  anchors?: readonly [string, string] | null;
}) {
  const tokens = useMemo(() => (language === null ? null : highlightLines(text, language)), [text, language]);
  return <>{markedLines(text, start, picked, anchors, tokens)}</>;
}

/** A line that opens or closes a fenced code block (```` ``` ````, or ```` ```python ```` with an
 *  info string). */
const FENCE = /^\s*```/;

/** One part of a text: lines written as prose, or the lines inside a fenced code block with the
 *  language its info string names. `start` is the number of the part's first non-empty line among
 *  the text's (`textLines`), so a part's lines keep the numbers a judge cites them by. */
type TextPart = { readonly text: string; readonly start: number; readonly code: boolean; readonly language: Language | null };

/** `text` cut into prose and the bodies of its fenced code blocks, in order. The fence lines
 *  themselves stay in the prose, as written, because a judge reads and numbers them too. A fence
 *  that is never closed runs to the end of the text. */
export function textParts(text: string, start = 0): TextPart[] {
  const parts: TextPart[] = [];
  let lines: string[] = [];
  let partStart = start;
  let next = start;
  let inCode = false;
  let language: Language | null = null;
  const flush = () => {
    if (lines.length > 0) parts.push({ text: lines.join("\n"), start: partStart, code: inCode, language: inCode ? language : null });
    lines = [];
    partStart = next;
  };
  for (const line of text.split("\n")) {
    const fence = FENCE.test(line);
    // A closing fence ends the code, and is the first line of the prose after it.
    if (fence && inCode) {
      flush();
      inCode = false;
      lines.push(line);
      if (NOT_PYTHON_WHITESPACE.test(line)) next++;
      continue;
    }
    lines.push(line);
    if (NOT_PYTHON_WHITESPACE.test(line)) next++;
    // An opening fence is the last line of the prose before the code.
    if (fence) {
      flush();
      inCode = true;
      language = languageOfFence(line.replace(FENCE, ""));
    }
  }
  flush();
  return parts;
}

/** Whether math in the text below is drawn (`ProseLines`), or shown as written. `Messages` sets
 *  it for each message, from the message's "Show as written" button. */
const DrawMath = createContext(true);

/** Inline math as MathML, or as written when Temml cannot read it. */
function InlineMath({ tex, raw }: { tex: string; raw: string }) {
  const markup = mathMarkup(tex, false);
  if (markup === null) return <span className={styles["mathError"]} title="This LaTeX could not be drawn">{raw}</span>;
  return <span className={styles["mathInline"]} title={raw} dangerouslySetInnerHTML={{ __html: markup }} />;
}

/** Prose lines with their LaTeX math drawn (`math.tsx` says which text is math). Display math
 *  takes the place of the lines it spans; it is marked whole when a picked line is among them.
 *  A picked line is drawn as written, with its anchored part marked (`markedLines`), so the mark
 *  matches the text a judge quoted. Lines are numbered from `start`, as `textLines` numbers them. */
function ProseLines({ text, start, picked, anchors }: {
  text: string;
  start: number;
  picked: readonly [number, number] | null;
  anchors: readonly [string, string] | null;
}) {
  const lines = text.split("\n");
  const numbers: (number | null)[] = [];
  let next = start;
  for (const line of lines) numbers.push(NOT_PYTHON_WHITESPACE.test(line) ? next++ : null);
  const isPicked = (number: number | null) => picked !== null && number !== null && picked[0] <= number && number <= picked[1];
  const nodes: ReactNode[] = [];
  let run: ReactNode[] = [];
  const flush = () => {
    if (run.length > 0) nodes.push(<Fragment key={nodes.length}>{run.flatMap((node, index) => (index === 0 ? [node] : ["\n", node]))}</Fragment>);
    run = [];
  };
  for (let index = 0; index < lines.length; index++) {
    const display = displayMathAt(lines, index);
    const markup = display === null ? null : mathMarkup(display.tex, true);
    if (display !== null && markup !== null) {
      flush();
      const raw = lines.slice(index, display.last + 1).join("\n");
      const firstPicked = numbers.slice(index, display.last + 1).find(isPicked);
      const formula = <div className={styles["mathDisplay"]} title={raw} dangerouslySetInnerHTML={{ __html: markup }} />;
      nodes.push(firstPicked === undefined || firstPicked === null ? <Fragment key={nodes.length}>{formula}</Fragment>
        : <mark className={`${styles["picked"]} ${styles["mathPicked"]}`} data-line={firstPicked} key={nodes.length}>{formula}</mark>);
      index = display.last;
      continue;
    }
    const line = lines[index]!;
    const number = numbers[index]!;
    if (isPicked(number)) run.push(<Fragment key={index}>{markedLines(line, number!, picked, anchors)}</Fragment>);
    else run.push(<Fragment key={index}>{inlineMathPieces(line).map((piece, at) =>
      piece.kind === "text" ? piece.text : <InlineMath key={at} tex={piece.tex} raw={piece.raw} />)}</Fragment>);
  }
  flush();
  return <>{nodes}</>;
}

/** `text` as prose in which each fenced code block is set as code, highlighted when its info
 *  string names a language, and LaTeX math is drawn (`ProseLines`) unless the message is shown as
 *  written. The lines `picked` are marked as `markedLines` marks them, numbered from `start`
 *  through the prose and the code alike. */
export function FencedText({ text, start = 0, picked = null, anchors = null }: {
  text: string;
  start?: number;
  picked?: readonly [number, number] | null;
  anchors?: readonly [string, string] | null;
}) {
  const drawMath = useContext(DrawMath);
  const parts = useMemo(() => textParts(text, start), [text, start]);
  return (
    <>
      {parts.map((part, index) => part.code
        ? <pre className={styles["fencedCode"]} key={index}><CodeLines text={part.text} language={part.language} start={part.start} picked={picked} anchors={anchors} /></pre>
        : drawMath ? <ProseLines key={index} text={part.text} start={part.start} picked={picked} anchors={anchors} />
        : <Fragment key={index}>{picked !== null ? markedLines(part.text, part.start, picked, anchors) : part.text}</Fragment>)}
    </>
  );
}

/** Whether any text of a message, its reasoning included, holds math that would be drawn. */
function messageHasMath(message: MessageData): boolean {
  return message.content.some((block) => {
    if (block.type === "text") return hasMath(block.text);
    if (block.type !== "reasoning") return false;
    const { reasoning, summary } = readReasoning(block);
    return hasMath(reasoning ?? "") || hasMath(summary ?? "");
  });
}

/** What the first line of a tool call shows in place of each argument shown below, as behaviors
 *  writes it (`ARGUMENT_BELOW_MARKER` in judging/agent_run_evidence.py). */
export const ARGUMENT_BELOW_MARKER = "<argument below>";

/** A string argument longer than this, in code points, is shown below the call even when it
 *  has no newline, as behaviors decides (`LONG_ARGUMENT_LENGTH`). */
export const LONG_ARGUMENT_LENGTH = 200;

/** Whether a string argument is shown after the JSON, on lines of its own. Length counts code
 *  points, as Python's `len` does. */
function isShownBelow(value: string): boolean {
  return value.includes("\n") || Array.from(value).length > LONG_ARGUMENT_LENGTH;
}

/** Compare two strings by code point, as Python sorts them. A plain sort compares UTF-16 units,
 *  which puts a character beyond U+FFFF before U+FFFF. */
function byCodePoint(a: string, b: string): number {
  const left = Array.from(a);
  const right = Array.from(b);
  for (let index = 0; index < Math.min(left.length, right.length); index++) {
    const difference = left[index]!.codePointAt(0)! - right[index]!.codePointAt(0)!;
    if (difference !== 0) return difference;
  }
  return left.length - right.length;
}

/** How the path to an argument writes one key, as behaviors writes it (`_path_step`): a key of
 *  letters, digits and `_` that does not start with a digit as it is, after a `.` unless it is the
 *  first step; any other key as a JSON string in brackets, with each `|` escaped (`["a.b"]`). */
function pathStep(key: string, first: boolean): string {
  if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) return first ? key : `.${key}`;
  return `[${JSON.stringify(key).replaceAll("|", "\\u007c")}]`;
}

/** The arguments of a tool call that are shown below the call, each with its path, such as
 *  `command` or `edits[0].new_string`.
 *
 *  An argument shown below is a string, at any depth in the arguments, that holds a newline or is
 *  longer than `LONG_ARGUMENT_LENGTH`. The arguments are searched depth first. An object's keys are taken in code point order. A list's
 *  items are taken in order. behaviors takes them in the same order (`_arguments_below`), so
 *  the viewer numbers their lines as a judge cites them. */
export function argumentsBelow(input: DataMap | null): ArgumentBelow[] {
  const found: ArgumentBelow[] = [];
  const visit = (value: DataValue | undefined, path: string, key: string | null, parent: DataMap | null): void => {
    if (typeof value === "string") {
      if (isShownBelow(value)) found.push({ path, text: value, key, parent });
    } else if (Array.isArray(value)) {
      value.forEach((item, index) => visit(item, `${path}[${index}]`, null, null));
    } else if (isDataMap(value)) {
      for (const child of Object.keys(value).sort(byCodePoint)) visit(value[child], path + pathStep(child, path === ""), child, value);
    }
  };
  if (input !== null) visit(input, "", null, null);
  return found;
}

/** An argument shown below a tool call (`argumentsBelow`).
 *
 *  Attributes:
 *    path: Its path in the arguments, such as `edits[0].new_string`.
 *    text: Its text.
 *    key: Its own key, or null for an item of a list. `languageOfArgument` reads it.
 *    parent: The object that holds it, or null for an item of a list, to find a file path beside
 *      it. */
export type ArgumentBelow = { readonly path: string; readonly text: string; readonly key: string | null; readonly parent: DataMap | null };

/** `value` with each argument shown below replaced by `ARGUMENT_BELOW_MARKER`. */
function withMarkers(value: DataValue): DataValue {
  if (typeof value === "string") return isShownBelow(value) ? ARGUMENT_BELOW_MARKER : value;
  if (Array.isArray(value)) return value.map(withMarkers);
  if (isDataMap(value)) return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, withMarkers(item)]));
  return value;
}

/** `value` as compact JSON with its keys sorted, as behaviors writes a tool call's arguments in its
 *  first line (`json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)`).
 *
 *  A number keeps JavaScript's form. A float that Python writes as `60.0` arrives here as `60`, so
 *  that line can differ from what the judge read. */
function compactSortedJson(value: DataValue | undefined): string {
  if (Array.isArray(value)) return `[${value.map(compactSortedJson).join(",")}]`;
  if (isDataMap(value)) {
    return `{${Object.keys(value).sort(byCodePoint).map((key) => `${JSON.stringify(key)}:${compactSortedJson(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value ?? null) ?? "null";
}

/** The kind of a line a judge can cite, as behaviors' `LineKind` names it: `L` for what a
 *  message says or does, and `R` for the message's reasoning. A line's label starts with its
 *  kind, and the two kinds are numbered apart. */
export type LineKind = "L" | "R";

/** The lines of a message's content that a judge can cite with labels of `kind`, as behaviors'
 *  `message_lines` writes them: line `n` of the result is `L<n>` (or `R<n>`) of the message.
 *
 *  The `L` lines:
 *  - A text block: its non-empty lines.
 *  - A tool call with no argument shown below: one line, `<tool call>name({...})</tool call>`.
 *  - A tool call with arguments shown below: its first line, `<tool call>name({...})`, with
 *    `ARGUMENT_BELOW_MARKER` in place of each argument shown below. Then the non-empty lines of
 *    each argument shown below (`argumentsBelow`).
 *
 *  The `R` lines: for each reasoning block in order, the non-empty lines of the model's own
 *  reasoning, then the non-empty lines of the provider's summary. A redacted block has none. */
export function citableLines(content: readonly ContentData[], kind: LineKind = "L"): string[] {
  const nonEmpty = (text: string) => textLines(text).filter(({ line }) => line !== null).map(({ text: line }) => line);
  return content.flatMap((block) => {
    if (kind === "R") {
      if (block.type !== "reasoning") return [];
      const { reasoning, summary, redacted } = readReasoning(block);
      return redacted ? [] : [...nonEmpty(reasoning ?? ""), ...nonEmpty(summary ?? "")];
    }
    if (block.type === "text") return nonEmpty(block.text);
    if (block.type !== "tool_use") return [];
    const below = argumentsBelow(block.input);
    const call = `<tool call>${block.name}(${compactSortedJson(withMarkers(block.input))})`;
    return [below.length === 0 ? `${call}</tool call>` : call, ...below.flatMap(({ text }) => nonEmpty(text))];
  });
}

/** How many of a text's lines a judge can cite: its non-empty lines. */
function citedTextLineCount(text: string): number {
  return textLines(text).filter(({ line }) => line !== null).length;
}

/** How many lines of its message a content block has that a judge can cite with labels of
 *  `kind`, as behaviors' `message_lines` counts them:
 *  - `L`: a text block's non-empty lines. A tool call's first line, then the non-empty lines of
 *    each of its arguments shown below. A reasoning block has none.
 *  - `R`: a reasoning block's non-empty lines of its reasoning and of its summary, or none if it
 *    is redacted. Any other block has none. */
export function citedLineCount(block: ContentData, kind: LineKind = "L"): number {
  if (kind === "R") {
    if (block.type !== "reasoning") return 0;
    const { reasoning, summary, redacted } = readReasoning(block);
    return redacted ? 0 : citedTextLineCount(reasoning ?? "") + citedTextLineCount(summary ?? "");
  }
  if (block.type === "text") return citedTextLineCount(block.text);
  if (block.type === "tool_use") return argumentsBelow(block.input).reduce((count, { text }) => count + citedTextLineCount(text), 1);
  return 0;
}

/** One content block of a message: text as prose, with fenced code blocks highlighted (`FencedText`)
 *  and its `picked` lines marked; reasoning and a
 *  tool call each collapsed under a summary. A reasoning block that has the provider's summary
 *  and the model's own reasoning shows the summary under the reasoning. A reasoning block with
 *  `picked` lines opens and highlights them. The text of a tool result is shown by
 *  `ToolResultText`. */
export function ContentBlock({ block, start = 0, picked = null, anchors = null, toolResult = false }: {
  block: ContentData;
  /** The number of the block's first line among its message's lines of the block's kind: `R`
   *  lines for a reasoning block, and `L` lines for any other block (`citedLineCount`). */
  start?: number;
  picked?: readonly [number, number] | null;
  /** The anchors of a span within the picked lines (`MessageSelector.anchors`). */
  anchors?: readonly [string, string] | null;
  /** Whether the block is in a tool result (a message with role `tool`). */
  toolResult?: boolean;
}) {
  switch (block.type) {
    case "text":
      if (toolResult && block.text) return <ToolResultText text={block.text} start={start} picked={picked} anchors={anchors} />;
      if (!block.text) return <div className={styles["prose"]}><em>Empty text</em></div>;
      return <div className={styles["prose"]}><FencedText text={block.text} start={start} picked={picked} anchors={anchors} /></div>;
    case "reasoning": {
      const { reasoning, summary, redacted } = readReasoning(block);
      if (redacted) {
        return <p className={styles["muted"]}>Reasoning redacted by provider.</p>;
      }
      // A block with only a summary shows it as the block's text. A block with both shows the
      // summary under the reasoning. The lines are numbered through the reasoning, then the
      // summary, as a judge cites them.
      const summaryStart = start + citedTextLineCount(reasoning ?? "");
      const last = summaryStart + citedTextLineCount(summary ?? "") - 1;
      const isPicked = picked !== null && picked[0] <= last && start <= picked[1];
      const text = (value: string, from: number) =>
        <FencedText text={value} start={from} picked={isPicked ? picked : null} anchors={anchors} />;
      return (
        <details className={styles["details"]} {...(isPicked ? { open: true } : {})}>
          <summary>{reasoning === null && summary !== null ? "Reasoning summary from the provider" : "Reasoning"}</summary>
          {/* Set off from the answer, as chat products show a model's thinking: smaller, dimmer
              text behind a rule, so the reader can tell the reasoning from what the model said. */}
          <div className={styles["reasoning"]}>
            <div className={styles["prose"]}>
              {reasoning !== null ? text(reasoning, start) : summary !== null ? text(summary, start) : "No reasoning text recorded."}
            </div>
            {reasoning !== null && summary !== null ? (
              <>
                <p className={styles["reasoningLabel"]}>Summary from the provider</p>
                <div className={styles["prose"]}>{text(summary, summaryStart)}</div>
              </>
            ) : null}
          </div>
        </details>
      );
    }
    case "tool_use":
      return <ToolCall block={block} start={start} picked={picked} anchors={anchors} />;
  }
}

/** The text of a tool result. A tool often returns a whole file, a long log, or JSON on one line,
 *  so the text scrolls inside a box of the same height as a tool call's arguments:
 *  - A text that is all JSON (`parseJsonObjectOrList`) is shown as indented JSON (`formatJsonToRead`), so code
 *    or a log inside it reads as lines.
 *  - Any other text is shown as prose.
 *  - A text with a picked line is shown at full height, as written, so the pane can scroll to the
 *    line and its line numbers stay the ones a judge cites. */
function ToolResultText({ text, start, picked, anchors }: {
  text: string;
  start: number;
  picked: readonly [number, number] | null;
  anchors: readonly [string, string] | null;
}) {
  const json = useMemo(() => parseJsonObjectOrList(text), [text]);
  const last = start + citedTextLineCount(text) - 1;
  if (picked !== null && picked[0] <= last && start <= picked[1]) {
    return <div className={styles["prose"]}>{markedLines(text, start, picked, anchors)}</div>;
  }
  if (json !== undefined) return <pre className={styles["toolResult"]}><CodeLines text={formatJsonToRead(json)} language="json" /></pre>;
  return <div className={`${styles["prose"]} ${styles["toolResult"]}`}>{text}</div>;
}

/** A tool call, collapsed under a summary. The call's arguments are shown as JSON. Each
 *  argument shown below is shown after the JSON, under its path.
 *
 *  When any line of the call is picked, the call is opened. Then:
 *  - When all its lines are picked, the whole call is highlighted.
 *  - When its first line is picked, the JSON is highlighted.
 *  - When lines of an argument are picked, those lines are highlighted, or only the span the
 *    `anchors` name. That argument is shown at full height, so the pane can scroll to the
 *    lines. The other arguments keep the height of a JSON block.
 *  - A span that starts or ends in the call's first line highlights the whole JSON, because the
 *    JSON is shown indented, not as the line a judge reads. */
function ToolCall({ block, start, picked, anchors }: {
  block: ToolContent;
  start: number;
  picked: readonly [number, number] | null;
  anchors: readonly [string, string] | null;
}) {
  const last = start + citedLineCount(block) - 1;
  const covers = (first: number, end: number) => picked !== null && picked[0] <= end && first <= picked[1];
  const isWhole = picked !== null && picked[0] <= start && last <= picked[1];
  const isFirstPicked = covers(start, start);
  let next = start + 1;
  return (
    <details className={isWhole ? `${styles["details"]} ${styles["picked"]}` : styles["details"]}
      {...(covers(start, last) ? { open: true } : {})} {...(isFirstPicked ? { "data-line": start } : {})}>
      <summary>Tool call · {block.name}</summary>
      <div className={styles["muted"]}>Call ID: {block.id}</div>
      {block.parse_error && <p className={styles["error"]}>{block.parse_error}</p>}
      {block.input === null ? <p className={styles["muted"]}>Arguments not yet received.</p>
        : <pre className={isFirstPicked && !isWhole ? styles["picked"] : undefined}>{JSON.stringify(withMarkers(block.input), null, 2)}</pre>}
      {argumentsBelow(block.input).map(({ path, text: argument, key, parent }, index) => {
        const first = next;
        next += citedTextLineCount(argument);
        const isPicked = covers(first, next - 1);
        const language = key === null ? null : languageOfArgument(block.name, key, parent);
        return (
          <div key={index}>
            <div className={styles["muted"]}>{path}</div>
            <pre className={isPicked ? styles["argument"] : undefined}>
              <CodeLines text={argument} language={language} start={first} picked={isPicked ? picked : null} anchors={anchors} />
            </pre>
          </div>
        );
      })}
    </details>
  );
}

/** For each content block of a message, the number of its first line among the message's lines
 *  of `kind`. The lines are the ones a judge can cite, counted as behaviors' `message_lines`
 *  counts them (judging/agent_run_evidence.py, `citedLineCount` here). */
function lineStarts(content: readonly ContentData[], kind: LineKind): number[] {
  let next = 0;
  return content.map((block) => {
    const start = next;
    next += citedLineCount(block, kind);
    return start;
  });
}

/** `messages`, each in its role's colours. `first` is the index of the first of them among the
 *  messages of the whole conversation, and `selected` the index there of the one a selector picks
 *  (`MessageSelector`), which is marked, and scrolled into view when it is picked. `lines` are the
 *  lines the selector picks within it, which are highlighted, and scrolled to in its place.
 *  `anchors` name a span within those lines (`MessageSelector.anchors`), and only that span is
 *  highlighted. `lineKind` is the kind of the picked lines (`MessageSelector.line_kind`): with `R`,
 *  `lines` are the message's reasoning lines, and the reasoning block that holds them opens. */
export function Messages({ messages, first = 0, selected = null, lines = null, anchors = null, lineKind = "L" }: {
  messages: readonly MessageData[];
  first?: number;
  selected?: number | null;
  lines?: readonly [number, number] | null;
  anchors?: readonly [string, string] | null;
  lineKind?: LineKind;
}) {
  const marked = useRef<HTMLElement>(null);
  const local = selected === null ? -1 : selected - first;
  // The messages a reader asked to see as written, with their math not drawn.
  const [asWritten, setAsWritten] = useState<ReadonlySet<number>>(new Set());
  const withMath = useMemo(() => messages.map(messageHasMath), [messages]);
  const toggle = (index: number) => setAsWritten((shown) => {
    const next = new Set(shown);
    if (!next.delete(index)) next.add(index);
    return next;
  });
  useEffect(() => {
    const message = marked.current;
    if (!message) return;
    return scrollIntoPane(message.querySelector<HTMLElement>("[data-line]") ?? message);
  }, [local, lines?.[0], lines?.[1], anchors?.[0], anchors?.[1], lineKind]);
  return (
    <div className={styles["messages"]}>
      {messages.map((message, index) => (
        <article className={styles["message"]} data-role={message.role} key={index}
          {...(index === local ? { "data-selected": "", ref: marked } : {})}>
          <header className={styles["role"]}>
            {message.role}
            {message.role === "tool" && (
              <>
                <span className={styles["muted"]}>{String(message["tool_call_id"] ?? "")}</span>
                {message["is_error"] === true && <span className={styles["error"]}>Tool error</span>}
              </>
            )}
            {withMath[index] && (
              <button type="button" className={styles["asWritten"]} aria-pressed={asWritten.has(index)} onClick={() => toggle(index)}>
                {asWritten.has(index) ? "Draw math" : "Show as written"}
              </button>
            )}
          </header>
          <DrawMath.Provider value={!asWritten.has(index)}>
          {message.content.length === 0 && <p className={styles["muted"]}>No content recorded.</p>}
          {index === local && lines !== null
            ? lineStarts(message.content, lineKind).map((start, blockIndex) => {
                const block = message.content[blockIndex]!;
                // A selector picks lines of one kind. A block of the other kind gets no pick, and
                // no start, since its lines are not counted.
                const ofPickedKind = (block.type === "reasoning" ? "R" : "L") === lineKind;
                return ofPickedKind
                  ? <ContentBlock block={block} key={blockIndex} start={start} picked={lines} anchors={anchors} toolResult={message.role === "tool"} />
                  : <ContentBlock block={block} key={blockIndex} toolResult={message.role === "tool"} />;
              })
            : message.content.map((block, blockIndex) => <ContentBlock block={block} key={blockIndex} toolResult={message.role === "tool"} />)}
          </DrawMath.Provider>
        </article>
      ))}
    </div>
  );
}

/** A token count a `Usage` record holds, or null when it is not a count (absent, null, negative,
 *  or not a finite number). */
function asTokenCount(value: DataValue | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

/** The token counts of several responses' `Usage` records (behaviors/types/response.py), summed,
 *  in a line: `21,345 input (20,480 cached) · 1,234 output (900 reasoning) tokens`. Input counts
 *  every input token: those not cached, and those read from or written to the prompt cache; the
 *  ones read from it are noted when there are any. Output notes the part spent on reasoning when
 *  any is reported. A record without valid input and output counts is left out, and the line says
 *  how many of the responses it covers. Null when it covers none. */
export function usageLine(usages: readonly (DataValue | undefined)[]): string | null {
  let input = 0;
  let cached = 0;
  let output = 0;
  let reasoning = 0;
  let count = 0;
  for (const usage of usages) {
    if (!isDataMap(usage)) continue;
    const uncached = asTokenCount(usage["input_tokens"]);
    const out = asTokenCount(usage["output_tokens"]);
    if (uncached === null || out === null) continue;
    const read = asTokenCount(usage["cache_read_input_tokens"]) ?? 0;
    input += uncached + read + (asTokenCount(usage["cache_write_input_tokens"]) ?? 0);
    cached += read;
    output += out;
    reasoning += asTokenCount(usage["reasoning_output_tokens"]) ?? 0;
    count++;
  }
  if (count === 0) return null;
  const inputText = `${input.toLocaleString()} input${cached > 0 ? ` (${cached.toLocaleString()} cached)` : ""}`;
  const outputText = `${output.toLocaleString()} output${reasoning > 0 ? ` (${reasoning.toLocaleString()} reasoning)` : ""}`;
  const partial = count < usages.length ? ` · ${count}/${usages.length} responses reporting usage` : "";
  return `${inputText} · ${outputText} tokens${partial}`;
}

/** The token counts of a rollout's turns (`usageLine`), from the `ModelResponse` a model may
 *  record in its turn's metadata. */
export function rolloutUsageLine(turns: readonly TurnData[]): string | null {
  return usageLine(turns.map((turn) => turn.metadata.find((entry) => entry.$type === MODEL_RESPONSE)?.["usage"]));
}
