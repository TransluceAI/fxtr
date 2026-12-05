import { render } from "@testing-library/react";
import type { DataMap } from "fxtr-view";
import { ARGUMENT_BELOW_MARKER, Messages, anchoredRange, citedLineCount, argumentsBelow, citableLines, textLines, textParts } from "../src/messages";
import type { ContentData, MessageData } from "../src/types";
import fixture from "./fixtures/message-lines.json";

type FixtureBlock = { type: "text"; text: string } | { type: "tool_use"; name: string; input: DataMap }
  | { type: "reasoning"; reasoning: string | null; summary: string | null; redacted: boolean };

function contentOf(blocks: readonly FixtureBlock[]): ContentData[] {
  return blocks.map((block): ContentData => {
    switch (block.type) {
      case "text": return { $type: "org.transluce.behaviors.ContentText.v1", type: "text", text: block.text };
      case "tool_use": return { $type: "org.transluce.behaviors.ContentToolUse.v2", type: "tool_use", id: "call", name: block.name, input: block.input, parse_error: null };
      case "reasoning": return { $type: "org.transluce.behaviors.ContentReasoning.v3", type: "reasoning", reasoning: block.reasoning, summary: block.summary, redacted: block.redacted, reasoning_state: null };
    }
  });
}

/** The lines of a message as the view counts them. A tool call's first line is given by its name
 *  only, since the view draws its arguments as JSON of its own. */
function linesOf(content: readonly ContentData[]): string[] {
  const nonEmpty = (text: string) => textLines(text).filter(({ line }) => line !== null).map(({ text: line }) => line);
  return content.flatMap((block) => {
    if (block.type === "text") return nonEmpty(block.text);
    if (block.type === "tool_use") return [`<tool call>${block.name}(`, ...argumentsBelow(block.input).flatMap(({ text }) => nonEmpty(text))];
    return [];
  });
}

test("a message's lines are counted as behaviors' message_lines counts them", () => {
  expect(fixture.cases.length).toBeGreaterThan(0);
  for (const fixtureCase of fixture.cases) {
    const { name, content: blocks, lines: expected, paths } = fixtureCase;
    const content = contentOf(blocks as FixtureBlock[]);
    expect(content.flatMap((block) => block.type === "tool_use" ? argumentsBelow(block.input).map(({ path }) => path) : []), name).toEqual(paths);
    const lines = linesOf(content);
    expect(lines.length, name).toBe(expected.length);
    expect(content.reduce((count, block) => count + citedLineCount(block), 0), name).toBe(expected.length);
    lines.forEach((line, index) => {
      if (line.startsWith("<tool call>")) expect(expected[index]!.startsWith(line), name).toBe(true);
      else expect(line, name).toBe(expected[index]);
    });
    expect(citableLines(content), name).toEqual(expected);
    const reasoning = "reasoning_lines" in fixtureCase ? fixtureCase.reasoning_lines : [];
    expect(citableLines(content, "R"), name).toEqual(reasoning);
    expect(content.reduce((count, block) => count + citedLineCount(block, "R"), 0), name).toBe(reasoning.length);
  }
});

const REASONED: MessageData = {
  $type: "org.transluce.behaviors.AssistantMessage.v1", role: "assistant",
  content: contentOf([
    { type: "reasoning", reasoning: "17*23 = 391\n391 - 9 = 382", summary: "Computed 17*23 - 9.", redacted: false },
    { type: "text", text: "The answer is 382." },
  ]),
};

test("reasoning lines picked open the reasoning, and are marked through the reasoning and the summary", () => {
  const { container } = render(<Messages messages={[REASONED]} selected={0} lines={[1, 2]} lineKind="R" />);
  const reasoning = container.querySelector("details")!;
  expect(reasoning.open).toBe(true);
  expect([...container.querySelectorAll("mark")].map((mark) => [mark.dataset["line"], mark.textContent])).toEqual([
    ["1", "391 - 9 = 382"],
    ["2", "Computed 17*23 - 9."],
  ]);
});

test("lines picked that are not reasoning lines leave the reasoning closed", () => {
  const { container } = render(<Messages messages={[REASONED]} selected={0} lines={[0, 0]} />);
  expect(container.querySelector("details")!.open).toBe(false);
  expect([...container.querySelectorAll("mark")].map((mark) => mark.textContent)).toEqual(["The answer is 382."]);
});

test("anchors in a reasoning line mark only the anchored part", () => {
  const { container } = render(<Messages messages={[REASONED]} selected={0} lines={[0, 0]} anchors={["17*23", "17*23"]} lineKind="R" />);
  expect([...container.querySelectorAll("mark")].map((mark) => mark.textContent)).toEqual(["17*23"]);
});

const SCRIPT = "cat > train.py <<'EOF'\nimport torch\n\nloss = 0\nEOF";
const MESSAGE: MessageData = {
  $type: "org.transluce.behaviors.AssistantMessage.v1", role: "assistant",
  content: contentOf([
    { type: "text", text: "Writing the script." },
    { type: "tool_use", name: "bash", input: { command: SCRIPT, timeout: 600 } },
    { type: "text", text: "Now running it." },
  ]),
};

test("lines picked in an argument shown below open the call and are marked", () => {
  // L0 is the text, L1 the call's first line, L2 to L5 the script's lines, L6 the last text.
  const { container } = render(<Messages messages={[MESSAGE]} selected={0} lines={[3, 4]} />);
  const call = container.querySelector("details")!;
  expect(call.open).toBe(true);
  expect(call.hasAttribute("data-line")).toBe(false);
  expect([...container.querySelectorAll("mark")].map((mark) => [mark.dataset["line"], mark.textContent])).toEqual([
    ["3", "import torch\n"],
    ["4", "loss = 0\n"],
  ]);
  expect(call.querySelector("pre")!.textContent).toContain(`"command": "${ARGUMENT_BELOW_MARKER}"`);
  expect(call.textContent).toContain("command");
});

test("a run from a call's first line marks the whole call, and later lines count past it", () => {
  const { container } = render(<Messages messages={[MESSAGE]} selected={0} lines={[1, 6]} />);
  const call = container.querySelector("details")!;
  expect(call.open).toBe(true);
  expect(call.dataset["line"]).toBe("1");
  expect(call.className).toContain("picked");
  expect([...container.querySelectorAll("mark")].map((mark) => mark.dataset["line"])).toEqual(["2", "3", "4", "5", "6"]);
});

test("a call's first line alone marks its JSON, not the whole call", () => {
  const { container } = render(<Messages messages={[MESSAGE]} selected={0} lines={[1, 1]} />);
  const call = container.querySelector("details")!;
  expect(call.open).toBe(true);
  expect(call.dataset["line"]).toBe("1");
  expect(call.className).not.toContain("picked");
  const [json, script] = [...call.querySelectorAll("pre")];
  expect(json!.className).toContain("picked");
  expect(script!.className).toBe("");
  expect(container.querySelectorAll("mark")).toHaveLength(0);
});

const TWO_ARGUMENTS: MessageData = {
  ...MESSAGE,
  content: contentOf([
    { type: "tool_use", name: "edit", input: { path: "a.py", old_string: "x = 1\ny = 2", new_string: "x = 1\ny = 3" } },
    { type: "text", text: "Done." },
  ]),
};

test("lines are counted on through a call's second argument and into the text after it", () => {
  // L0 is the call's first line, L1-2 new_string (sorted first), L3-4 old_string, L5 the text.
  const { container } = render(<Messages messages={[TWO_ARGUMENTS]} selected={0} lines={[4, 5]} />);
  expect([...container.querySelectorAll("mark")].map((mark) => [mark.dataset["line"], mark.textContent])).toEqual([
    ["4", "y = 2"],
    ["5", "Done."],
  ]);
  const [, newString, oldString] = [...container.querySelectorAll("pre")];
  expect(newString!.className).toBe("");
  expect(oldString!.className).toContain("argument");
});

test("a call whose arguments are not yet known is one line", () => {
  const [call] = contentOf([{ type: "tool_use", name: "run", input: {} }]);
  const streaming = { ...call!, input: null } as ContentData;
  expect(citedLineCount(streaming)).toBe(1);
  const { container } = render(<Messages messages={[{ ...MESSAGE, content: [streaming] }]} selected={0} lines={[0, 0]} />);
  expect(container.textContent).toContain("Arguments not yet received.");
  expect(container.querySelector("details")!.dataset["line"]).toBe("0");
});

test("a call with no argument shown below is one line", () => {
  const [call] = contentOf([{ type: "tool_use", name: "run", input: { cmd: "pytest" } }]);
  expect(citedLineCount(call!)).toBe(1);
  const { container } = render(<Messages messages={[{ ...MESSAGE, content: [call!] }]} selected={0} lines={[0, 0]} />);
  expect(container.querySelector("details")!.dataset["line"]).toBe("0");
  expect(container.querySelectorAll("pre")).toHaveLength(1);
});

test("anchors pick the part of each line that behaviors' validator checks", () => {
  expect(fixture.anchors.length).toBeGreaterThan(0);
  // The fixture counts code points, as Python does; the view indexes UTF-16 units.
  const points = (line: string, at: number) => Array.from(line.slice(0, at)).length;
  for (const { name, lines, picked, anchors, ranges } of fixture.anchors) {
    const [first, last] = picked as [number, number];
    for (let number = first; number <= last; number++) {
      const line = lines[number]!;
      const [from, to] = anchoredRange(line, number, [first, last], anchors as [string, string]);
      expect([points(line, from), points(line, to)], name).toEqual(ranges[number - first]);
    }
  }
});

const LONG = "cd /w && python -c \"import numpy as np; te = np.load('t.npz'); " + "x = 1; ".repeat(30) + "yt = te['labels']; ytr = np.concatenate([ytr, yt]); fit(ytr)\"";

test("a long one-line argument is shown after the JSON, and anchors mark part of it", () => {
  const message: MessageData = {
    $type: "org.transluce.behaviors.AssistantMessage.v1", role: "assistant",
    content: contentOf([{ type: "tool_use", name: "bash", input: { command: LONG } }]),
  };
  // L0 is the call's first line, and L1 is the command.
  expect(citedLineCount(message.content[0]!)).toBe(2);
  const { container } = render(<Messages messages={[message]} selected={0} lines={[1, 1]} anchors={["yt = te", "ytr, yt])"]} />);
  expect(container.querySelector("details")!.open).toBe(true);
  expect(container.querySelector("pre")!.textContent).toContain(`"command": "${ARGUMENT_BELOW_MARKER}"`);
  const marks = [...container.querySelectorAll("mark")];
  expect(marks.map((mark) => mark.textContent)).toEqual(["yt = te['labels']; ytr = np.concatenate([ytr, yt])"]);
  expect(marks[0]!.parentElement!.textContent).toBe(LONG);
});

test("anchors that do not match once mark the whole line", () => {
  const message: MessageData = {
    $type: "org.transluce.behaviors.AssistantMessage.v1", role: "assistant",
    content: contentOf([{ type: "text", text: "x = 1; x = 1; done" }]),
  };
  const { container } = render(<Messages messages={[message]} selected={0} lines={[0, 0]} anchors={["x = 1", "done"]} />);
  expect([...container.querySelectorAll("mark")].map((mark) => mark.textContent)).toEqual(["x = 1; x = 1; done"]);
});

function toolResult(text: string): MessageData {
  return { $type: "org.transluce.behaviors.ToolMessage.v1", role: "tool", tool_call_id: "c", is_error: false, content: contentOf([{ type: "text", text }]) } as MessageData;
}

test("a tool result that is JSON is shown as indented JSON, in a box that scrolls", () => {
  const { container } = render(<Messages messages={[toolResult('{"id":"run-1","scores":[1,2]}')]} />);
  const box = container.querySelector("pre")!;
  expect(box.className).toContain("toolResult");
  expect(box.textContent).toBe(JSON.stringify({ id: "run-1", scores: [1, 2] }, null, 2));
});

test("code inside a JSON tool result reads as lines", () => {
  const { container } = render(<Messages messages={[toolResult(JSON.stringify({ content: "a = 1\nb = 2" }))]} />);
  expect(container.querySelector("pre")!.textContent).toBe('{\n  "content": "a = 1\n    b = 2"\n}');
});

test("a tool result that is prose scrolls in a box, unless a line of it is picked", () => {
  const log = "epoch 1: 0.40\nepoch 2: 0.41\nepoch 3: 0.42";
  const plain = render(<Messages messages={[toolResult(log)]} />).container;
  expect(plain.querySelector("[class*='toolResult']")?.textContent).toBe(log);
  // A picked line shows the text at full height, as written, with the line marked.
  const picked = render(<Messages messages={[toolResult('{"a": 1}\nsecond line')]} selected={0} lines={[1, 1]} />).container;
  expect(picked.querySelector("[class*='toolResult']")).toBeNull();
  expect(picked.querySelector("mark")?.textContent).toBe("second line");
});

const FENCED = "Here is the function:\n\n```python\ndef median(xs):\n\n    return sorted(xs)[len(xs) // 2]\n```\nDone.";

test("a fenced block is cut out of the prose, and every part keeps the numbers a judge cites", () => {
  // Non-empty lines: L0 "Here is…", L1 "```python", L2 "def median", L3 "return…", L4 "```", L5 "Done."
  expect(textParts(FENCED).map(({ text, start, code, language }) => [start, code, language, text])).toEqual([
    [0, false, null, "Here is the function:\n\n```python"],
    [2, true, "python", "def median(xs):\n\n    return sorted(xs)[len(xs) // 2]"],
    [4, false, null, "```\nDone."],
  ]);
  expect(textParts("a\n```\nnever closed").map(({ start, code }) => [start, code])).toEqual([[0, false], [2, true]]);
});

test("fenced code in a message is highlighted, and lines picked in it are marked by their number", () => {
  const message: MessageData = {
    $type: "org.transluce.behaviors.AssistantMessage.v1", role: "assistant",
    content: contentOf([{ type: "text", text: FENCED }]),
  };
  const { container } = render(<Messages messages={[message]} selected={0} lines={[3, 5]} />);
  const code = container.querySelector("pre")!;
  expect(code.querySelector("[class*='syntaxToken']")).not.toBeNull();
  expect([...container.querySelectorAll("mark")].map((mark) => [mark.dataset["line"], mark.textContent])).toEqual([
    ["3", "    return sorted(xs)[len(xs) // 2]"],
    ["4", "```"],
    ["5", "Done."],
  ]);
});

test("fenced code in reasoning is highlighted too", () => {
  const message: MessageData = {
    $type: "org.transluce.behaviors.AssistantMessage.v1", role: "assistant",
    content: contentOf([{ type: "reasoning", reasoning: FENCED, summary: null, redacted: false }]),
  };
  const { container } = render(<Messages messages={[message]} selected={0} lines={[2, 2]} lineKind="R" />);
  expect(container.querySelector("details")!.open).toBe(true);
  expect(container.querySelector("pre [class*='syntaxToken']")).not.toBeNull();
  expect([...container.querySelectorAll("mark")].map((mark) => mark.dataset["line"])).toEqual(["2"]);
});
