import { fireEvent, render } from "@testing-library/react";
import { Messages } from "../src/messages";
import { displayMathAt, hasMath, inlineMathPieces } from "../src/math";
import type { MessageData } from "../src/types";

test("inline math is \\(...\\) or a $ pair that reads as math, never prices or code", () => {
  expect(inlineMathPieces("so \\(1/2\\) wins")).toEqual([
    { kind: "text", text: "so " }, { kind: "math", tex: "1/2", raw: "\\(1/2\\)" }, { kind: "text", text: " wins" },
  ]);
  expect(inlineMathPieces("p is $\\frac12$.").map((piece) => piece.kind)).toEqual(["text", "math", "text"]);
  // Prices, an escaped dollar, a dollar after a space, and math in a code span stay text.
  for (const line of ["It costs $20 and $30.", "Pay \\$5 or $ 6 $", "Use `$x$` in code", "a $$ b"]) {
    expect(inlineMathPieces(line).every((piece) => piece.kind === "text"), line).toBe(true);
  }
});

test("display math runs from a line that opens it to the line that closes it", () => {
  const lines = ["Initially:", "", "\\[", "P(\\text{car})=\\frac13", "\\]", "$$x^2$$", "\\[ never closed"];
  expect(displayMathAt(lines, 2)).toEqual({ last: 4, tex: "\nP(\\text{car})=\\frac13\n" });
  expect(displayMathAt(lines, 5)).toEqual({ last: 5, tex: "x^2" });
  expect(displayMathAt(lines, 6)).toBeNull();
  expect(displayMathAt(lines, 0)).toBeNull();
  expect(hasMath("It costs $20.")).toBe(false);
  expect(hasMath("\\[\n\\boxed{\\frac12}\n\\]")).toBe(true);
});

const ANSWER = "The answer is \\(1/2\\), not \\(2/3\\).\n\n\\[\n\\boxed{\\frac12}\n\\]\nSo switching wins half the time.";
const MESSAGE: MessageData = {
  $type: "org.transluce.behaviors.AssistantMessage.v1", role: "assistant",
  content: [{ $type: "org.transluce.behaviors.ContentText.v1", type: "text", text: ANSWER }],
};

test("math is drawn as MathML, and lines keep the numbers a judge cites", () => {
  // L0 the answer line, L1 "\[", L2 "\boxed…", L3 "\]", L4 the last line.
  const { container } = render(<Messages messages={[MESSAGE]} selected={0} lines={[2, 2]} />);
  expect(container.querySelectorAll("math")).toHaveLength(3);
  // A cited line inside display math marks the whole formula, at the first cited line.
  const marks = [...container.querySelectorAll("mark")];
  expect(marks.map((mark) => mark.dataset["line"])).toEqual(["2"]);
  expect(marks[0]!.querySelector("math[display='block']")).not.toBeNull();
});

test("a cited line with inline math is shown as written, so its anchors can be marked", () => {
  const { container } = render(<Messages messages={[MESSAGE]} selected={0} lines={[0, 0]} anchors={["\\(1/2\\)", "\\(1/2\\)"]} />);
  expect([...container.querySelectorAll("mark")].map((mark) => mark.textContent)).toEqual(["\\(1/2\\)"]);
  // The display formula below is still drawn.
  expect(container.querySelector("math[display='block']")).not.toBeNull();
});

test("Show as written shows the message's LaTeX as the judge read it", () => {
  const { container, getByRole } = render(<Messages messages={[MESSAGE]} />);
  expect(container.querySelectorAll("math")).toHaveLength(3);
  fireEvent.click(getByRole("button", { name: "Show as written" }));
  expect(container.querySelectorAll("math")).toHaveLength(0);
  expect(container.textContent).toContain("\\boxed{\\frac12}");
  fireEvent.click(getByRole("button", { name: "Draw math" }));
  expect(container.querySelectorAll("math")).toHaveLength(3);
});

test("LaTeX that cannot be read is shown as written, and nothing in it runs", () => {
  const message: MessageData = { ...MESSAGE, content: [{ ...MESSAGE.content[0]!, text: "Broken \\(\\frac{1}{\\) and \\(\\href{javascript:alert(1)}{x}\\)" } as never] };
  const { container } = render(<Messages messages={[message]} />);
  expect(container.textContent).toContain("\\(\\frac{1}{\\)");
  // An untrusted \href is drawn as text: no link, and no attribute that could run it.
  expect(container.querySelector("a, [href]")).toBeNull();
});
