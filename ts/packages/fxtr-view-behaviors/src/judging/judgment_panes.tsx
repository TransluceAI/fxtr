// Two parts of a judgment that open in panes of their own (judgment_pane_params.ts): the
// conversation and the output schema. Each starts with a header as the judgment's panel does, its
// title naming the part, then its sections, each under a small heading, as a transcript's turns
// are.
//
// The conversation pane shows how `judge` made the judgment. Its header says how many tokens the
// answers used; each answer in the conversation says how it went. The whole conversation with the model comes first, as one list of messages: the messages `judge` filled in, each answer the model gave,
// marked valid or invalid with what was wrong, the correction `judge` sent after each invalid
// answer, and a call that failed. Each section `judge` filled in is collapsed under its name
// (request_sections.tsx), and expand all and collapse all beside the Messages heading open or close
// them all (collapsible.tsx). The arguments `judge` was given follow (judge_arguments.tsx): the
// entities, the output schema and the sampling parameters. A judgment still being made (a step's
// live preview, partial_judgment.tsx) lists its answers the same way, ending in the answer being
// written.

import shared from "../behaviors.module.css";
import type { EntityID } from "fxtr-view";
import { countLabel } from "../entities";
import { usageLine } from "../messages";
import { reasonsOf } from "./attempt_outcome";
import { ExpandAllButtons, ExpandAllScope, useExpandAll } from "./collapsible";
import { JudgeArguments } from "./judge_arguments";
import { ConversationMessage, collapsesAnyPart } from "./request_sections";
import { outputSchemaOf } from "./output_schema";
import styles from "./judging.module.css";
import type { AttemptData, JudgmentData } from "./types";
import type { MessageData } from "../types";

/** What came of an attempt: its answer was valid (`judge` kept it), invalid (`judge` sent it back
 *  with what was wrong), or the model call failed and there was no answer. */
export function outcomeOf(attempt: Pick<AttemptData, "response">): "valid" | "invalid" | "call failed" {
  if (attempt.response.kind === "model_call_failure") return "call failed";
  return reasonsOf(attempt).length === 0 ? "valid" : "invalid";
}

/** How a judgment's attempts went, in a line: how many there were, then how many answers were
 *  invalid and how many calls failed, when any were (`3 attempts · 1 invalid · 1 call failed`). */
export function attemptsLine(judgment: { readonly attempts: readonly Pick<AttemptData, "response">[] }): string {
  const outcomes = judgment.attempts.map(outcomeOf);
  const invalid = outcomes.filter((outcome) => outcome === "invalid").length;
  const failed = outcomes.filter((outcome) => outcome === "call failed").length;
  return [
    countLabel(outcomes.length, "attempt"),
    ...(invalid > 0 ? [`${invalid} invalid`] : []),
    ...(failed > 0 ? [failed === 1 ? "1 call failed" : `${failed} calls failed`] : []),
  ].join(" · ");
}

/** One entry of a judgment's conversation: a message with its note and, for an invalid answer,
 *  what was wrong (`streaming` for an answer still being written); a call that failed, which has
 *  no message; or a call in flight with no answer yet (`pending`). */
export type ConversationEntry =
  | { readonly message: MessageData; readonly note?: string; readonly problems?: readonly string[]; readonly streaming?: boolean }
  | { readonly failure: string; readonly note: string }
  | { readonly pending: string };

/** The note on the answer of attempt number `index` (from 0), saying how it went, and, when it
 *  was invalid, what was wrong with it. */
function answerNote(attempt: Pick<AttemptData, "response">, index: number): { note: string; problems: string[] } {
  const outcome = outcomeOf(attempt);
  return { note: `attempt ${index + 1} · ${outcome}`, problems: outcome === "invalid" ? reasonsOf(attempt) : [] };
}

/** An attempt's answer as entries of the conversation, each message with its note (`answerNote`),
 *  or its failed call. These read from the attempt's response alone. */
export function answerEntries(attempt: Pick<AttemptData, "response">, index: number): ConversationEntry[] {
  if (attempt.response.kind === "model_call_failure") {
    return [{ failure: `${attempt.response.category}: ${attempt.response.description}`, note: `attempt ${index + 1} · call failed` }];
  }
  return attempt.response.output.map((message) => ({ message, ...answerNote(attempt, index) }));
}

/** A judgment's whole conversation with the model, in order. Each attempt's request is the one
 *  before it, then that attempt's answer, then the correction `judge` sent; so the first request
 *  is the messages `judge` filled in, each later request adds an answer and a correction, and the
 *  last attempt's answer (or its failed call) ends it. */
export function conversationOf(judgment: JudgmentData): ConversationEntry[] {
  const attempts = judgment.attempts;
  const first = attempts[0];
  if (first === undefined) return [];
  const entries: ConversationEntry[] = first.request.context.map((message) => ({ message }));
  attempts.forEach((attempt, index) => {
    const next = attempts[index + 1];
    if (next !== undefined) {
      // What the next request added: this attempt's answer, then the correction after it.
      const added = next.request.context.slice(attempt.request.context.length);
      added.slice(0, -1).forEach((message) => entries.push({ message, ...answerNote(attempt, index) }));
      const correction = added.at(-1);
      if (correction !== undefined) entries.push({ message: correction, note: `added by judge after attempt ${index + 1}` });
    } else {
      entries.push(...answerEntries(attempt, index));
    }
  });
  return entries;
}

/** Whether a message of the conversation has a collapsed part. A message still being written has
 *  none (`ConversationMessage`). */
function hasCollapsedPart(entries: readonly ConversationEntry[]): boolean {
  return entries.some((entry) => "message" in entry && entry.streaming !== true
    && entry.message.content.some((block) => block.type === "text" && collapsesAnyPart(block.text)));
}

/** How `judge` made the judgment: its header with the tokens its answers used, its whole
 *  conversation with the model (where each answer says how it went), then the arguments `judge` was given.
 *  When the conversation has collapsed parts, expand all and collapse all beside the Messages
 *  heading open or close all of them. */
export function JudgeConversationView({ judgment, id }: { judgment: JudgmentData; id: EntityID }) {
  // The tokens the answers used. A failed call has no response, and is not counted.
  const usage = usageLine(judgment.attempts.flatMap((attempt) => (attempt.response.kind === "model_response" ? [attempt.response["usage"]] : [])));
  const entries = conversationOf(judgment);
  const [all, changeAll] = useExpandAll();
  return (
    <>
      <header className={shared["header"]}>
        <span className={shared["kind"]}>Judgment</span>
        <h2>Judge conversation</h2>
        {usage !== null && <div className={shared["muted"]}>{usage}</div>}
      </header>
      <ExpandAllScope value={all}>
        <JudgeMessages entries={entries} onExpandAll={changeAll} />
      </ExpandAllScope>
      <JudgeArguments judgment={judgment} id={id} />
    </>
  );
}

/** Entries of a judgment's conversation with the model (`conversationOf`, or the answers of a
 *  judgment still being made), under the heading "Messages". `onExpandAll` enables controls for
 *  its collapsed sections; the live preview omits them. */
export function JudgeMessages({ entries, onExpandAll }: { entries: readonly ConversationEntry[]; onExpandAll?: (open: boolean) => void }) {
  return (
    <section className={shared["exchange"]} aria-label="Messages">
      <div className={styles["sectionHeading"]}>
        <h3 className={shared["turn-number"]}>Messages</h3>
        {onExpandAll !== undefined && hasCollapsedPart(entries) && <ExpandAllButtons onChange={onExpandAll} />}
      </div>
      {entries.length === 0 && <p className={shared["muted"]}>This judgment recorded no request.</p>}
      {entries.map((entry, index) => "failure" in entry
        ? (
          <p className={shared["error"]} key={index}>
            <span className={shared["muted"]}>{entry.note}:</span> {entry.failure}
          </p>
        )
        : "pending" in entry ? <p className={shared["muted"]} key={index}>{entry.pending}</p>
        : <ConversationMessage message={entry.message} {...(entry.note === undefined ? {} : { note: entry.note })} problems={entry.problems ?? []} streaming={entry.streaming ?? false} key={index} />)}
    </section>
  );
}

/** The output schema as formatted JSON. */
export function SchemaView({ judgment }: { judgment: JudgmentData }) {
  const schema = outputSchemaOf(judgment);
  const text = schema === null ? null : JSON.stringify(schema, null, 2);
  return (
    <>
      <header className={shared["header"]}>
        <span className={shared["kind"]}>Judgment</span>
        <h2>Output schema</h2>
        {text !== null && <div className={shared["muted"]}>JSON Schema · {countLabel(text.split("\n").length, "line")}</div>}
      </header>
      {text === null
        ? <p className={shared["muted"]}>This judgment records no output schema.</p>
        : <section aria-label="Output schema"><pre className={styles["json"]}>{text}</pre></section>}
    </>
  );
}
