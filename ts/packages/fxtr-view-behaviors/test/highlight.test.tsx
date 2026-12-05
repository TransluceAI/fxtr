import { render } from "@testing-library/react";
import { CodeLines } from "../src/messages";
import { highlightLines, languageOfArgument, languageOfFence, languageOfFileExtension, type Language } from "../src/highlight";

const SAMPLES: Record<Language, string> = {
  python: "import numpy as np\nyt = te['labels']  # the test labels\nprint(f'{yt}')",
  shellscript: 'cd /work && python -c "print(1)" 2>&1 | tee log.txt\nexport X=1',
  json: '{\n  "id": "run-1",\n  "n": 3,\n  "ok": true\n}',
  diff: "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 2",
  typescript: "const x: number = 1;\nexport function f(a: string): void {}",
  yaml: "name: run\nsteps:\n  - id: 1",
};

test("each language is highlighted, its lines matching the text's lines, in colours for both schemes", () => {
  for (const [language, text] of Object.entries(SAMPLES) as [Language, string][]) {
    const lines = highlightLines(text, language);
    expect(lines, language).not.toBeNull();
    expect(lines!.map((line) => line.map((token) => token.content).join("")), language).toEqual(text.split("\n"));
    const colours = new Set(lines!.flat().map((token) => token.style["--shiki-dark"]).filter((colour) => colour !== undefined));
    expect(colours.size, language).toBeGreaterThan(1);
    expect(lines!.flat().every((token) => (token.style["--shiki-light"] === undefined) === (token.style["--shiki-dark"] === undefined)), language).toBe(true);
  }
});

test("a language comes from what the run says, and is never guessed", () => {
  expect(languageOfFence("python")).toBe("python");
  expect(languageOfFence(" ts title=x.ts")).toBe("typescript");
  expect(languageOfFence("")).toBeNull();
  expect(languageOfFence("rust")).toBeNull();
  expect(languageOfFileExtension("src/train.py")).toBe("python");
  expect(languageOfFileExtension("config.yml")).toBe("yaml");
  expect(languageOfFileExtension("README")).toBeNull();
  expect(languageOfArgument("bash", "command", {})).toBe("shellscript");
  expect(languageOfArgument("write_json", "command", {})).toBeNull();
  expect(languageOfArgument("python", "code", {})).toBe("python");
  expect(languageOfArgument("apply", "patch", {})).toBe("diff");
  expect(languageOfArgument("write_file", "content", { path: "train.py", content: "x" })).toBe("python");
  expect(languageOfArgument("write_file", "content", { content: "x" })).toBeNull();
  // Only a file's text takes the path's language: a note beside the path does not.
  expect(languageOfArgument("write_file", "notes", { path: "train.py", notes: "x" })).toBeNull();
});

test("a cited span inside highlighted code is marked and keeps its colours", () => {
  const text = SAMPLES.python;
  const { container } = render(<pre><CodeLines text={text} language="python" start={0} picked={[1, 1]} anchors={["te['labels']", "te['labels']"]} /></pre>);
  const mark = container.querySelector("mark")!;
  expect(mark.textContent).toBe("te['labels']");
  expect(mark.dataset["line"]).toBe("1");
  expect(mark.innerHTML).toContain("--shiki-dark");
  expect(container.textContent).toBe(text);
});

test("text with no known language is shown plain", () => {
  const { container } = render(<pre><CodeLines text={"just text\nmore"} language={null} /></pre>);
  expect(container.textContent).toBe("just text\nmore");
  expect(container.querySelectorAll("span")).toHaveLength(0);
});
