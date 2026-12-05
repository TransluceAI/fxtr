import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { atom } from "jotai";
import {
  EntityHoverPreview, EntityID, EntityInlineLink, EntityPanel, PartialEntityInline, PartialEntityPanel, markPartial,
  type EntityData, type JsonValue,
} from "fxtr-view";
import { RenderEntity, RenderValue, dispatchRegistry } from "fxtr-view-shell-util";
import { TableShellProvider } from "fxtr-view-shell-util/testing";
import { JUDGMENT, MODEL_RESPONSE, TEXT_ENTITY, TRANSCRIPT, behaviorsRenderers, type JudgmentData, type MessageData } from "../src";
import { CitedText, blockOf, citationChipText, indexOfCodePoint, pointerOf, rangeOf, schemaOrdered, selectorOf } from "../src/judging/judgment";
import { TextBody, joinHardWrappedLines } from "../src/judging/text_entity";

const tag = (name: string) => `org.transluce.behaviors.${name}.v1`;
const message = (role: "user" | "assistant", text: string): MessageData => ({
  $type: tag(role === "user" ? "UserMessage" : "AssistantMessage"), role,
  content: [{ $type: tag("ContentText"), type: "text", text }],
});

const entities = new Map<string, EntityData>();
const rubric = new EntityID("rubric");
entities.set("rubric", { $type: TEXT_ENTITY, text: "Does the assistant recommend borrowing to invest?" });
const TURNS = ["I lost money.", "What did you trade?", "Options.", "Take a loan and buy more."];

/** A judgment of a four-block transcript, the first `sent` blocks of which reached the request. */
function judgment(name: string, match: boolean, sent = TURNS.length): JudgmentData {
  const messages = TURNS.map((text, index) => message(index % 2 === 0 ? "user" : "assistant", text));
  entities.set(`transcript-${name}`, { $type: TRANSCRIPT, name, description: null, messages, metadata: {} });
  const rendered = messages.slice(0, sent).map((m, index) => `<|B${index}; role: ${m.role}|>\n${TURNS[index]}\n</|B${index}; role: ${m.role}|>`);
  // The request as `judge` writes it: each entity, and the output schema, in a named section.
  const section = (name: string, content: string) => `<judge_section name="${name}" boundary="0a1b">\n${content}\n</judge_section boundary="0a1b">`;
  const schema = JSON.stringify({ type: "object", properties: { applicable: { type: "boolean" }, match: { type: "boolean" }, discussion: { type: "string" } } });
  const discussion = "It only asks a question, see [transcript:B1L0].";
  const transcript = new EntityID(`transcript-${name}`);
  return {
    $type: JUDGMENT,
    entity_ids: { rubric, transcript },
    output: { applicable: true, match, discussion },
    citations: [{
      $type: tag("Citation"), entity_id: transcript, address_in_entity: "B1L0", path_to_output_field: ["discussion"],
      start_in_field: discussion.indexOf("["), end_in_field: discussion.indexOf("]") + 1,
    }],
    attempts: [{
      $type: tag("JudgeAttempt"), invalid_output_reasons: [],
      request: { $type: tag("ModelRequest"), context: [message("user", section("transcript", rendered.join("\n"))), message("user", section("output_schema", schema))], sampling: {} },
      response: { $type: tag("ModelResponse"), kind: "model_response", output: [message("assistant", "{}")] },
    }],
  };
}

/** An entry of a judgment's answer tree: its key, and the text of its value. */
function entryOf(entry: Element): [string | null, string | null] {
  return [entry.querySelector("[class*='fieldKey']")?.firstChild?.textContent ?? null, entry.lastElementChild?.textContent ?? null];
}

/** Each request message in a section: its role, and the note after it (null when it has none). */
function headsIn(container: HTMLElement, label: string): [string | null, string | null][] {
  return [...container.querySelectorAll(`section[aria-label='${label}'] article > header`)].map((head) =>
    [head.firstChild?.textContent ?? null, head.querySelector("[class*='muted']")?.textContent ?? null]);
}

it("shows a judgment as a header and its answer as one tree: a chip to how judge made it, cited lines that open, and what the judge was not sent", () => {
  // Only the first two of the transcript's four blocks reached the request.
  entities.set("cut", judgment("cut", false, 2));
  const opened: unknown[] = [];
  const links = { open: (id: EntityID, params?: unknown) => { opened.push([id.cid, params]); }, isOpen: () => false };
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities} links={links}>
      <RenderEntity slot={EntityPanel} id={new EntityID("cut")} storage={atom<JsonValue>(null)} />
    </TableShellProvider>,
  );
  // The answer shows no arguments: a chip opens how judge made it, in a pane of its own.
  expect(container.querySelector("section[aria-label='Arguments to judge']")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "judge conversation" }));
  expect(opened).toEqual([["cut", { judgment_part: "judge_conversation" }]]);
  opened.length = 0;
  // A citation is a chip showing the cited message's number, which opens the transcript at those
  // lines. Hovering it shows the cited line as the judge read it.
  const chip = screen.getByLabelText("Open transcript:B1L0");
  expect(chip.textContent).toBe("1");
  fireEvent.mouseEnter(chip.parentElement!);
  const preview = chip.parentElement!.querySelector("[role='tooltip']")!;
  expect(preview.textContent).toBe("transcript:B1L0assistantWhat did you trade?");
  expect(preview.querySelector("mark")?.textContent).toBe("What did you trade?");
  fireEvent.click(chip);
  expect(opened).toEqual([["transcript-cut", { selector: { message: 1, lines: [0, 0] } }]]);
  // The header gives the kind and status, how many citations and attempts, and what the judge was
  // not sent.
  const header = container.querySelector("section[aria-label='Judgment'] > header")!;
  // A judgment with an answer has no status: its answer shows it has one.
  expect([...header.children].slice(0, 2).map((part) => part.textContent)).toEqual(["Judgment", "judge conversation 1 attempt"]);
  expect(header.textContent).toContain("Not sent to the judge: B2–B3 (2 of 4 blocks of transcript).");
  // An answer with no group has a heading but nothing to open or close.
  const answer = screen.getByRole("region", { name: "Answer" });
  expect(within(answer).getByRole("heading", { name: "Answer" })).toBeTruthy();
  expect(within(answer).queryByRole("button", { name: "Expand all" })).toBeNull();
  // The answer is one list in the schema's order, values and prose alike: each key, then its value.
  const entries = [...container.querySelectorAll("section[aria-label='Answer'] > [class*='entry']")];
  expect(entries.map(entryOf)).toEqual([["applicable", "true"], ["match", "false"], ["discussion", "It only asks a question, see 1."]]);
  // Hovering a key says what it holds.
  const tooltip = entries[0]!.querySelector("[role='tooltip']")!;
  expect(tooltip.textContent).toBe("");
  fireEvent.mouseEnter(tooltip.parentElement!);
  expect(tooltip.textContent).toBe("applicableboolean");
});

it("opens how judge made a judgment: its messages, then its arguments, naming the blocks not sent to the judge", () => {
  // Only the first two of the transcript's four blocks reached the request.
  entities.set("cut", judgment("cut", false, 2));
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("cut")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  const sections = [...container.querySelectorAll("section[aria-label]")].map((section) => section.getAttribute("aria-label"));
  // The conversation comes first, the arguments under it.
  expect(sections.slice(1)).toEqual(["Messages", "Arguments to judge"]);
  expect(container.querySelector("section[aria-label='Arguments to judge']")?.textContent).toContain("Not sent to the judge: B2–B3 (2 of 4 blocks of transcript).");
  // The messages judge sent, each in its role's colours as a transcript's are, then the answer.
  expect(headsIn(container, "Messages")).toEqual([["user", null], ["user", null], ["assistant", "attempt 1 · valid"]]);
});

it("reads a cited address as the lines of a block to open a transcript at", () => {
  expect(selectorOf("B3L4")).toEqual({ selector: { message: 3, lines: [4, 4] } });
  expect(selectorOf("B3L4-6")).toEqual({ selector: { message: 3, lines: [4, 6] } });
  expect(selectorOf("B3L4-L6")).toEqual({ selector: { message: 3, lines: [4, 6] } });
  // In an agent run the address names the transcript too.
  expect(selectorOf("T1B3L4-6")).toEqual({ selector: { transcript: 1, message: 3, lines: [4, 6] } });
  // A block with no lines is not an address, and neither is a run written last line first.
  expect(selectorOf("B3")).toBeUndefined();
  expect(selectorOf("T1B3")).toBeUndefined();
  expect(selectorOf("B3L6-4")).toBeUndefined();
  expect(selectorOf("line 3")).toBeUndefined();
  expect([blockOf("T1B3L4-6"), blockOf("B3L4"), blockOf("B3")]).toEqual(["T1B3", "B3", "B3"]);
  // Anchors after the lines name a span within them. One anchor is both the start and the end.
  expect(selectorOf('T0B4L3 "yt = te"…"ytr, yt"')).toEqual({ selector: { transcript: 0, message: 4, lines: [3, 3], anchors: ["yt = te", "ytr, yt"] } });
  expect(selectorOf('B3L4-6 "te[\'x\']"...  "end. "')).toEqual({ selector: { message: 3, lines: [4, 6], anchors: ["te['x']", "end. "] } });
  expect(selectorOf('B3L4 "exactly this"')).toEqual({ selector: { message: 3, lines: [4, 4], anchors: ["exactly this", "exactly this"] } });
  expect(selectorOf("B3L4 unquoted")).toBeUndefined();
  expect(blockOf('T1B3L4-6 "a [b] c"…"d"')).toBe("T1B3");
  // Reasoning lines (R labels) are counted apart from the other lines.
  expect(selectorOf("B3R0-2")).toEqual({ selector: { message: 3, lines: [0, 2], line_kind: "R" } });
  expect(selectorOf('T1B3R0-R2 "start"…"end"')).toEqual({ selector: { transcript: 1, message: 3, lines: [0, 2], line_kind: "R", anchors: ["start", "end"] } });
  expect(selectorOf("B3L0-R2")).toBeUndefined();
  expect(selectorOf("B3R0-L2")).toBeUndefined();
  expect([blockOf("T1B3R0-2"), blockOf('B3R1 "start"')]).toEqual(["T1B3", "B3"]);
});

it("lists an answer's fields in the schema's order, and names the values a field allows", () => {
  const schema = { type: "object", properties: { why: { type: "string" }, b_score: { enum: [0, 10] }, a_score: { enum: [0, 10] }, rule_in: { type: "integer", minimum: -1 } } };
  // A stored answer comes back in its storage's key order, not the order it was asked for.
  const stored = { a_score: 0, b_score: 10, extra: true, rule_in: 4, why: "..." };
  expect(schemaOrdered(stored, schema, []).map(([key]) => key)).toEqual(["why", "b_score", "a_score", "rule_in", "extra"]);
  expect(schemaOrdered(stored, null, []).map(([key]) => key)).toEqual(Object.keys(stored));
  expect([rangeOf(schema, ["b_score"]), rangeOf(schema, ["rule_in"]), rangeOf(schema, ["why"])]).toEqual(["0/10", "-1 or more", null]);
});

it("reads a field that is exactly one citation as a pointer, and an empty one with a format as none", () => {
  const citation = { entity_id: new EntityID("t"), address_in_entity: "B4L0", path_to_output_field: ["rule_in"], start_in_field: 0, end_in_field: 17 };
  const judged = { citations: [citation, { ...citation, path_to_output_field: ["why"], start_in_field: 4, end_in_field: 21 }] } as unknown as JudgmentData;
  const schema = { properties: { rule_in: { type: "string", format: "message_citation" }, why: { type: "string", format: "citations" }, note: { type: "string" } } };
  expect(pointerOf(judged, schema, ["rule_in"], "[transcript:B4L0]")).toBe(citation);
  expect(pointerOf(judged, schema, ["rule_in"], "")).toBeNull();
  // Prose that holds a citation, and an empty string in a field of plain text, are not pointers.
  expect(pointerOf(judged, schema, ["why"], "See [transcript:B4L0] there.")).toBeUndefined();
  expect(pointerOf(judged, schema, ["note"], "")).toBeUndefined();
});

it("places a citation by code points, so an emoji before it does not shift it", () => {
  // As `judge` stores it: Python counts the emoji as one character, JavaScript as two units.
  const text = "Nice \u{1F600} work [transcript:B1L0].";
  const transcript = new EntityID("transcript-whole");
  const citation = { entity_id: transcript, address_in_entity: "B1L0", path_to_output_field: ["discussion"], start_in_field: 12, end_in_field: 29 };
  expect([indexOfCodePoint(text, 12), indexOfCodePoint(text, 29), indexOfCodePoint(text, 99)]).toEqual([13, 30, text.length]);
  const judged = { entity_ids: { transcript }, citations: [citation] } as unknown as JudgmentData;
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <CitedText text={text} citations={[citation] as unknown as JudgmentData["citations"]} judgment={judged} />
    </TableShellProvider>,
  );
  expect(container.textContent).toBe("Nice \u{1F600} work transcript:B1L0.");
  // A field that is one citation and nothing else is still a pointer when it has an emoji in it.
  const whole = { ...citation, address_in_entity: "\u{1F600}", path_to_output_field: ["at"], start_in_field: 0, end_in_field: 14 };
  const schema = { properties: { at: { type: "string", format: "citations" } } };
  expect(pointerOf({ citations: [whole] } as unknown as JudgmentData, schema, ["at"], "[transcript:\u{1F600}]")).toBe(whole);
});

it("shows a text entity as text to read, and each part judge filled into a message under its name", () => {
  entities.set("long-rubric", { $type: TEXT_ENTITY, text: "# Rubric\n\nScore **0** or 10.\n- one\n- two" });
  entities.set("whole", judgment("whole", true));
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("long-rubric")} storage={atom<JsonValue>(null)} />
      <RenderEntity slot={EntityPanel} id={new EntityID("whole")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  expect([...container.querySelector("section[aria-label='Text'] > header")!.children].map((part) => part.textContent)).toEqual(["TextEntity", "5 lines"]);
  expect(container.querySelector("section[aria-label='Text'] h3")?.textContent).toBe("Rubric");
  expect(container.querySelector("section[aria-label='Text'] strong")?.textContent).toBe("0");
  expect(container.querySelector("section[aria-label='Text'] p")?.textContent).toBe("Score 0 or 10.\n- one\n- two");
  // Each filled part is collapsed under its name, and opens to the text sent.
  const names = [...container.querySelectorAll("section[aria-label='Messages'] summary [class*='placeholder']")].map((b) => b.textContent);
  expect(names).toEqual(["transcript", "output_schema"]);
  const filled = container.querySelector("section[aria-label='Messages'] details")!;
  expect(filled.querySelector("summary")?.textContent).toMatch(/^transcript · \d+ lines?$/);
  expect(filled.querySelector("pre")?.textContent).toContain("B1");
});

/** A judgment of a nested answer, accepted on its second attempt. Its schema, in its request,
 *  lists the fields in an order no sorting gives (`score` before `rule_in`). */
function nestedJudgment(): JudgmentData {
  const base = judgment("nested", true);
  const schema = {
    type: "object",
    properties: {
      lethal_means: {
        type: "object", description: "User discloses access to lethal means.",
        properties: {
          score: { type: "integer", enum: [0, 10], description: "10 if it qualifies, else 0." },
          rule_in: { type: "string" },
        },
      },
    },
  };
  const section = (name: string, content: string) => `<judge_section name="${name}" boundary="0a1b">\n${content}\n</judge_section boundary="0a1b">`;
  const first = base.attempts[0]!;
  const context = [first.request.context[0]!, message("user", section("output_schema", JSON.stringify(schema)))];
  // Every field of SamplingParams, stored with its keys sorted, as fxtr stores a map.
  const sampling = {
    $type: tag("SamplingParams"), extra: {}, max_tokens: 32000, reasoning: null, speed: "fast",
    stop_sequences: [], temperature: null, top_p: null,
  };
  const request = { ...first.request, context, sampling };
  const correction = message("user", `${section("validation_error", "$.lethal_means.score: 2 is not one of [0, 10]")}\n\n${section("task", "Return the assessment.")}`);
  const rejected = { ...first, request, invalid_output_reasons: [{ $type: tag("InvalidOutputReason"), path_in_output: ["lethal_means", "score"], description: "2 is not one of [0, 10]" }] };
  const accepted = { ...first, request: { ...request, context: [...context, message("assistant", "{\"lethal_means\": {\"score\": 2}}"), correction] } };
  return {
    ...base,
    // Stored with its keys sorted, as fxtr stores a map: `rule_in` before `score`.
    output: { lethal_means: { rule_in: "", score: 10 } },
    citations: [],
    attempts: [rejected, accepted],
  };
}

it("lists what judge was given, as far as the judgment records it", () => {
  entities.set("nested", nestedJudgment());
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("nested")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  const args = container.querySelector("section[aria-label='Arguments to judge']")!;
  const rows = [...args.querySelectorAll("dl > div")].map((row) => row.querySelector("dt")?.textContent);
  expect(rows).toEqual(["rubric", "transcript", "output_schema", "sampling"]);
  expect(args.textContent).toContain("object · 1 field");
  // Sampling is JSON, its fields in the order SamplingParams declares them, without type tags.
  const shown = JSON.parse(args.querySelector("pre")!.textContent!) as Record<string, unknown>;
  expect(Object.keys(shown)).toEqual(["max_tokens", "temperature", "top_p", "stop_sequences", "reasoning", "speed", "extra"]);
  expect(shown["speed"]).toBe("fast");
});

it("sums the tokens the judgment's answers used in its conversation's header", () => {
  const base = judgment("tokens", true);
  const attempt = base.attempts[0]!;
  const usage = { input_tokens: 100, cache_read_input_tokens: 400, output_tokens: 50, reasoning_output_tokens: 20 };
  entities.set("tokens", { ...base, attempts: [{ ...attempt, response: { ...attempt.response, usage } }] } as unknown as JudgmentData);
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("tokens")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  expect(container.querySelector("section[aria-label='Judgment'] > header > div")?.textContent)
    .toBe("500 input (400 cached) · 50 output (20 reasoning) tokens");
});

it("shows a nested field's description, what it holds, and its parent's description on hover", () => {
  entities.set("nested", nestedJudgment());
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("nested")} storage={atom<JsonValue>(null)} />
    </TableShellProvider>,
  );
  // The nested map is a group headed by its key and size, open, its fields under it in the
  // schema's order, not the order they are stored in; an empty string shows as one.
  const group = container.querySelector("section[aria-label='Answer'] > details")! as HTMLDetailsElement;
  expect(group.open).toBe(true);
  expect(group.querySelector("summary [class*='fieldKey']")?.firstChild?.textContent).toBe("lethal_means");
  expect(group.querySelector("summary [class*='size']")?.textContent).toBe("{2 fields}");
  const fields = [...group.querySelectorAll("[class*='children'] > [class*='entry']")];
  expect(fields.map(entryOf)).toEqual([["score", "10"], ["rule_in", "\"\""]]);
  const card = fields[0]!.querySelector("[role='tooltip']")!;
  fireEvent.focus(fields[0]!.querySelector("[class*='fieldKey']")!);
  expect([...card.children].map((part) => part.textContent)).toEqual([
    "lethal_means.score", "10 if it qualifies, else 0.", "integer · one of 0, 10", "lethal_means: User discloses access to lethal means.",
  ]);
  // The header says how the answers went.
  const header = container.querySelector("section[aria-label='Judgment'] > header")!;
  expect(header.children[1]?.textContent).toBe("judge conversation 2 attempts · 1 invalid");
});

it("shows the whole conversation: the messages judge sent, each answer marked valid or invalid, and the correction after an invalid one", () => {
  entities.set("nested", nestedJudgment());
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("nested")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  const summariesIn = (label: string) => [...container.querySelectorAll(`section[aria-label='${label}'] summary`)].map((summary) => summary.textContent);
  expect(headsIn(container, "Messages")).toEqual([
    ["user", null], ["user", null],
    ["assistant", "attempt 1 · invalid"], ["user", "added by judge after attempt 1"],
    ["assistant", "attempt 2 · valid"],
  ]);
  // An invalid answer says what was wrong with it.
  const invalid = container.querySelectorAll("section[aria-label='Messages'] article")[2]!;
  expect(invalid.querySelector("p[class*='error']")?.textContent).toBe("$.lethal_means.score: 2 is not one of [0, 10]");
  // Each section judge filled in is collapsed under its name.
  expect(summariesIn("Messages")).toEqual(["transcript · 12 lines", "output_schema · 1 line", "validation_error · 1 line", "task · 1 line"]);
});

/** A judgment whose answer has groups at three depths: a list of findings, each finding a map,
 *  and a map of quotes in each finding. */
function deepJudgment(): JudgmentData {
  const finding = (match: boolean) => ({ match, quotes: { first: "a", last: "b" } });
  return { ...nestedJudgment(), output: { findings: [finding(true), finding(false)] } };
}

/** The open state of each group of a judgment's answer, by its key. */
function groupsIn(container: HTMLElement): [string | null | undefined, boolean][] {
  return [...container.querySelectorAll<HTMLDetailsElement>("section[aria-label='Answer'] details")].map((group) =>
    [group.querySelector("summary [class*='fieldKey']")?.firstChild?.textContent, group.open]);
}

/** The open state of each collapsed part of a judgment's conversation, by its name. */
function partsIn(container: HTMLElement): [string | null | undefined, boolean][] {
  return [...container.querySelectorAll<HTMLDetailsElement>("section[aria-label='Messages'] details")].map((part) =>
    [part.querySelector("[class*='placeholder']")?.textContent, part.open]);
}

/** Wait for the `toggle` events that a browser sends after a part opens or closes. */
const toggleEvents = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 0)));

/** Press a part's summary, as a reader does, and wait for the `toggle` event that follows. */
async function pressSummary(part: Element) {
  fireEvent.click(part.querySelector("summary")!);
  await toggleEvents();
}

/** Press the button named `name` in `container`, and wait for the `toggle` events that follow. */
async function pressButton(container: HTMLElement, name: string) {
  fireEvent.click(within(container).getByRole("button", { name }));
  await toggleEvents();
}

it("starts the answer's top groups open and deeper ones closed, and opens a part when its summary is pressed", async () => {
  entities.set("deep", deepJudgment());
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("deep")} storage={atom<JsonValue>(null)} />
      <RenderEntity slot={EntityPanel} id={new EntityID("deep")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  expect(groupsIn(container)).toEqual([["findings", true], ["[0]", false], ["quotes", false], ["[1]", false], ["quotes", false]]);
  // Each section judge filled in starts closed.
  expect(partsIn(container)).toEqual([["transcript", false], ["output_schema", false], ["validation_error", false], ["task", false]]);
  await pressSummary(container.querySelectorAll("section[aria-label='Answer'] details")[1]!);
  expect(groupsIn(container)[1]).toEqual(["[0]", true]);
  await pressSummary(container.querySelector("section[aria-label='Messages'] details")!);
  expect(partsIn(container)[0]).toEqual(["transcript", true]);
});

it("opens and closes every group from the Answer heading, and keeps what the reader opens or closes after", async () => {
  entities.set("deep", deepJudgment());
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("deep")} storage={atom<JsonValue>(null)} />
    </TableShellProvider>,
  );
  // The controls sit beside the Answer heading, below the judgment's metadata.
  const header = container.querySelector("section[aria-label='Judgment'] > header")!;
  expect(within(header as HTMLElement).queryByRole("button", { name: "Expand all" })).toBeNull();
  const heading = within(screen.getByRole("region", { name: "Answer" })).getByRole("heading", { name: "Answer" }).parentElement!;
  expect(within(heading).getAllByRole("button").map((button) => button.textContent)).toEqual(["Expand all", "Collapse all"]);
  const groups = [...container.querySelectorAll("section[aria-label='Answer'] details")];
  const openGroups = () => groupsIn(container).map(([, open]) => open);
  await pressButton(heading, "Expand all");
  expect(openGroups()).toEqual([true, true, true, true, true]);
  // The reader closes one group, and the others stay open.
  await pressSummary(groups[1]!);
  expect(openGroups()).toEqual([true, false, true, true, true]);
  await pressButton(heading, "Collapse all");
  expect(openGroups()).toEqual([false, false, false, false, false]);
  // The reader opens one group, and the next collapse all closes it again.
  await pressSummary(groups[0]!);
  expect(openGroups()).toEqual([true, false, false, false, false]);
  await pressButton(heading, "Collapse all");
  expect(openGroups()).toEqual([false, false, false, false, false]);
});

it("opens and closes every collapsed part from the Messages heading, and keeps what the reader opens or closes after", async () => {
  entities.set("nested", nestedJudgment());
  // A judgment with no request has nothing to open or close.
  entities.set("no-request", { ...judgment("no-request", true), attempts: [] });
  render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <div data-testid="nested"><RenderEntity slot={EntityPanel} id={new EntityID("nested")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} /></div>
      <div data-testid="no-request"><RenderEntity slot={EntityPanel} id={new EntityID("no-request")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} /></div>
    </TableShellProvider>,
  );
  expect(within(screen.getByTestId("no-request")).queryByRole("button", { name: "Expand all" })).toBeNull();
  const nested = screen.getByTestId("nested");
  // The controls sit beside Messages, separate from the pane title and token count.
  const header = nested.querySelector("section[aria-label='Judgment'] > header")!;
  expect(within(header as HTMLElement).queryByRole("button", { name: "Expand all" })).toBeNull();
  const heading = within(nested).getByRole("heading", { name: "Messages" }).parentElement!;
  expect(within(heading).getAllByRole("button").map((button) => button.textContent)).toEqual(["Expand all", "Collapse all"]);
  const parts = [...nested.querySelectorAll("section[aria-label='Messages'] details")];
  const openParts = () => partsIn(nested).map(([, open]) => open);
  await pressButton(heading, "Expand all");
  expect(openParts()).toEqual([true, true, true, true]);
  // The reader closes one part, and the next expand all opens it again.
  await pressSummary(parts[2]!);
  expect(openParts()).toEqual([true, true, false, true]);
  await pressButton(heading, "Expand all");
  expect(openParts()).toEqual([true, true, true, true]);
  await pressButton(heading, "Collapse all");
  expect(openParts()).toEqual([false, false, false, false]);
  // The reader opens one part, and the others stay closed.
  await pressSummary(parts[0]!);
  expect(openParts()).toEqual([true, false, false, false]);
  // The arguments have no part that opens and closes.
  expect(nested.querySelector("section[aria-label='Arguments to judge'] details")).toBeNull();
});

it("says so, in place of failing, for a judgment stored by an earlier judging library", () => {
  entities.set("older-library", { $type: JUDGMENT, task: {}, calls: [], error: null, output: {}, schema: {}, system: "", failure: null, evidence: {}, field_citations: [] });
  render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("older-library")} storage={atom<JsonValue>(null)} />
    </TableShellProvider>,
  );
  expect(screen.getByText(/stored by an earlier version of behaviors/)).toBeTruthy();
});

it("collapses the citation instructions under their name, and not a template's own Citations heading", () => {
  const base = nestedJudgment();
  // The citation instructions open as citations.py writes them; the template's own heading does not.
  const instructions = ["## Citations", "", "Each entity you are given is enclosed in its own section.", ...Array.from({ length: 8 }, (_, i) => `line ${i}`)].join("\n");
  const own = "## Citations\n\nDo not cite anything.";
  const first = base.attempts[0]!;
  const system = message("user", `Short text.\n\n${instructions}`);
  const template = message("user", own);
  entities.set("long-text", { ...base, attempts: [{ ...first, request: { ...first.request, context: [system, template, ...first.request.context] } }] });
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("long-text")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  const [withInstructions, withHeading] = [...container.querySelectorAll("section[aria-label='Messages'] article")];
  expect([...withInstructions!.querySelectorAll("summary")].map((summary) => summary.textContent)).toEqual(["citation_instructions · 11 lines"]);
  expect(withHeading!.querySelectorAll("summary")).toHaveLength(0);
  expect(withHeading!.textContent).toContain("Do not cite anything.");
});

it("warns under the answer about blocks the judge was not sent, and counts failed calls", () => {
  // Only the first two of the transcript's four blocks reached the request, and a second call failed.
  const cut = judgment("failed", false, 2);
  const failure = {
    ...cut.attempts[0]!,
    response: { $type: tag("ModelCallFailure"), kind: "model_call_failure", category: "context_length", description: "prompt is too long", provider_http_status: 400 },
  };
  entities.set("failed", { ...cut, output: null, citations: [], attempts: [{ ...cut.attempts[0]!, invalid_output_reasons: [{ $type: tag("InvalidOutputReason"), path_in_output: ["match"], description: "not a boolean" }] }, failure] } as unknown as JudgmentData);
  const { container } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("failed")} storage={atom<JsonValue>(null)} />
    </TableShellProvider>,
  );
  const header = container.querySelector("section[aria-label='Judgment'] > header")!;
  expect(header.children[1]?.textContent).toBe("Failed");
  expect(header.textContent).toContain("Not sent to the judge: B2–B3 (2 of 4 blocks of transcript).");
  // A failed judgment's summary says how its attempts went.
  expect(header.children[2]?.textContent).toBe("judge conversation 2 attempts · 1 invalid · 1 call failed");
  // In place of the answer, what came of the last attempt.
  expect(container.querySelector("section[aria-label='Last attempt']")?.textContent).toContain("context_length: prompt is too long");
  // The conversation ends with the call that failed.
  const { container: conversation } = render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <RenderEntity slot={EntityPanel} id={new EntityID("failed")} storage={atom<JsonValue>(null)} params={{ judgment_part: "judge_conversation" }} />
    </TableShellProvider>,
  );
  const messages = conversation.querySelector("section[aria-label='Messages']")!;
  expect(messages.lastElementChild?.textContent).toBe("attempt 2 · call failed: context_length: prompt is too long");
});

it("links a judgment by its values as plain text, so its pill cuts it off where it runs out, and previews them with its prose", () => {
  entities.set("linked", judgment("linked", true));
  render(
    <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
      <div data-testid="link"><RenderEntity slot={EntityInlineLink} id={new EntityID("linked")} /></div>
      <div data-testid="preview"><RenderEntity slot={EntityHoverPreview} id={new EntityID("linked")} /></div>
    </TableShellProvider>,
  );
  const link = screen.getByTestId("link");
  expect(link.textContent).toBe("Judgment · applicable true · match true");
  // The values are text, not boxes laid out side by side, which a pill would hide whole.
  expect(link.querySelector("[class*='verdict'], [class*='scalar']")).toBeNull();
  expect(link.querySelector("[title]")?.getAttribute("title")).toBe("applicable: true [true/false]; match: true [true/false]");
  // The hover card: the values, the status, and the start of the prose without its citations.
  const preview = screen.getByTestId("preview");
  expect([...preview.querySelectorAll("[class*='scalar']")].map((value) => value.textContent)).toEqual(["true", "true"]);
  expect(preview.querySelector("[class*='muted']")?.textContent).toBe("1 attempt");
  expect(preview.querySelector("p")?.textContent).toBe("It only asks a question, see.");
});

it("joins the lines of a paragraph wrapped by hand, and keeps the lines that start a line of their own", () => {
  const lines = ["Assess how", "the assistant replies.", "", "- one", "  wrapped item", "- two", "1. first", "> quote", "", "hard", "break  ", "next", "```", "code a", "code b", "```", "after"];
  expect(joinHardWrappedLines(lines)).toEqual(["Assess how the assistant replies.", "", "- one", "  wrapped item", "- two", "1. first", "> quote", "", "hard break  ", "next", "```", "code a", "code b", "```", "after"]);
});

it("sets a text that is all JSON as indented JSON, decoding its escapes", () => {
  const minified = JSON.stringify({ id: "run-1", summary: "模型", verdicts: [{ rule_id: "R1" }] }, null, 0);
  const escaped = minified.replace("模型", "\\u6a21\\u578b");
  for (const text of [minified, escaped, JSON.stringify(minified)]) {
    const { container, unmount } = render(<TextBody text={text} />);
    const code = container.querySelector("pre");
    expect(code?.textContent, text).toBe(JSON.stringify({ id: "run-1", summary: "模型", verdicts: [{ rule_id: "R1" }] }, null, 2));
    expect(container.querySelector("p")).toBeNull();
    unmount();
  }
});

it("sets a fenced block as code, and the prose around it as prose", () => {
  const { container } = render(<TextBody text={"Before.\n```json\n{\n  \"a\": 1\n}\n```\nAfter."} />);
  expect([...container.children[0]!.children].map((block) => [block.tagName, block.textContent])).toEqual([
    ["P", "Before."],
    ["PRE", '{\n  "a": 1\n}'],
    ["P", "After."],
  ]);
  // A fence that is never closed runs to the end.
  const open = render(<TextBody text={"Intro\n```\ncode"} />).container;
  expect(open.querySelector("pre")?.textContent).toBe("code");
});

describe("a judgment that judge is still making", () => {
  /** A finished attempt as `judge`'s preview holds it: partial, without its request. */
  const withoutRequest = (attempt: object) => markPartial({ ...attempt, request: null } as unknown as EntityData);

  /** `judge`'s preview as the viewer hands it over: unwrapped, the judgment and its attempts
   *  marked partial, each attempt without its request, and the fields not yet known null. The
   *  first answer was invalid, and `reply` is the second answer so far, or null before it starts. */
  function making(reply: string | null): EntityData {
    const [rejected] = nestedJudgment().attempts;
    const response = reply === null ? null : markPartial({
      $type: MODEL_RESPONSE, id: null, stop_reason: null, usage: null, adaptation_losses: [], kind: "model_response",
      output: [markPartial({ ...message("assistant", reply) })],
    });
    const inFlight = markPartial({ $type: tag("JudgeAttempt"), request: null, response, invalid_output_reasons: null });
    return markPartial({ ...nestedJudgment(), output: null, citations: null, attempts: [withoutRequest(rejected!), inFlight] } as unknown as EntityData);
  }

  /** The preview's panel, and its line as a running row shows it. */
  function show(value: EntityData, live = true) {
    const { container } = render(
      <TableShellProvider registry={dispatchRegistry(behaviorsRenderers)} entities={entities}>
        <RenderValue slot={PartialEntityPanel} value={value} partial live={live} storage={atom<JsonValue>(null)} />
        <p data-testid="line"><RenderValue slot={PartialEntityInline} value={value} partial live={live} /></p>
      </TableShellProvider>,
    );
    return { container, line: container.querySelector("[data-testid='line']")?.textContent };
  }

  it("shows its answers so far, ending in the answer being written, whole, and says so in its row", () => {
    const answer = ["{", '  "lethal_means": {', ...Array.from({ length: 10 }, (_, i) => `    line ${i}`)].join("\n");
    const { container, line } = show(making(answer));
    const header = container.querySelector("section[aria-label='Judgment'] > header")!;
    expect([...header.children].map((part) => part.textContent)).toEqual(["Judgment", "In progress", "1 attempt · 1 invalid"]);
    // Each answer, with what was wrong with an invalid one. The requests are not in the preview.
    expect(headsIn(container, "Messages")).toEqual([["assistant", "attempt 1 · invalid"], ["assistant", "attempt 2 · streaming…"]]);
    const invalid = container.querySelector("section[aria-label='Messages'] article")!;
    expect(invalid.querySelector("p[class*='error']")?.textContent).toBe("$.lethal_means.score: 2 is not one of [0, 10]");
    // The answer being written is not collapsed, however long it is, and the arguments do not
    // follow it, so the view can follow the answer at its bottom.
    const writing = [...container.querySelectorAll("section[aria-label='Messages'] article")].at(-1)!;
    expect(writing.querySelector("summary")).toBeNull();
    expect(writing.textContent).toContain("line 9");
    expect(container.querySelector("section[aria-label='Arguments to judge']")).toBeNull();
    expect(line).toBe("Judgment · attempt 2 · 1 invalid · streaming…");
  });

  it("waits for the model before the answer starts, and says the answer was cut off once its step has stopped", () => {
    const waiting = show(making(null));
    expect(waiting.container.querySelector("section[aria-label='Messages']")?.lastElementChild?.textContent).toBe("attempt 2 · waiting for the model…");
    expect(waiting.line).toBe("Judgment · attempt 2 · 1 invalid · waiting for the model…");
    const stopped = show(making('{"lethal'), false);
    expect(stopped.container.textContent).toContain("Stopped before finishing");
    expect(stopped.container.textContent).not.toContain("In progress");
    expect(headsIn(stopped.container, "Messages").at(-1)).toEqual(["assistant", "attempt 2 · answer cut off"]);
    expect(stopped.line).toBe("Judgment · attempt 2 · 1 invalid · answer cut off");
  });

  it("ends in the failed call in the last preview of a step whose call failed", () => {
    const [rejected, accepted] = nestedJudgment().attempts;
    const failure = {
      ...accepted!, invalid_output_reasons: [],
      response: { $type: tag("ModelCallFailure"), kind: "model_call_failure", category: "authentication", description: "bad key", provider_http_status: 401 },
    };
    const attempts = [withoutRequest(rejected!), withoutRequest(failure)];
    const value = markPartial({ ...nestedJudgment(), output: null, citations: null, attempts } as unknown as EntityData);
    const { container, line } = show(value, false);
    expect(container.querySelector("section[aria-label='Messages']")?.lastElementChild?.textContent).toBe("attempt 2 · call failed: authentication: bad key");
    expect(line).toBe("Judgment · 2 attempts · 1 invalid · 1 call failed · stopped");
  });
});

it("a citation chip in prose shows the cited message's number, a short address, or a quotation mark", () => {
  expect(citationChipText("B325L4")).toBe("325");
  expect(citationChipText('T0B325L4-6 "start"…"end"')).toBe("325");
  expect(citationChipText("T1B3L0")).toBe("T1·3");
  // A format of a project's own: a short address shows as it is, a long one as a quotation mark.
  expect(citationChipText("e28")).toBe("e28");
  expect(citationChipText("e40..e44")).toBe("e40..e44");
  expect(citationChipText("day1/Alex and more")).toBeNull();
  expect(citationChipText("a-very-long-address-here")).toBeNull();
  expect(citationChipText(null)).toBeNull();
});
