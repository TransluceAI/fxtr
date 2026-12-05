import { describe, expect, it } from "vitest";
import { formatJsonToRead, parseJsonObjectOrList } from "../src/json_text";

const RECORD = { id: "run-343408", verdicts: [{ rule_id: "R1", verdict: "violated" }] };

describe("parseJsonObjectOrList", () => {
  it("reads JSON written the ways models and tools write it", () => {
    expect(parseJsonObjectOrList(JSON.stringify(RECORD))).toEqual(RECORD);
    expect(parseJsonObjectOrList(`  ${JSON.stringify(RECORD, null, 2)}\n`)).toEqual(RECORD);
    expect(parseJsonObjectOrList(JSON.stringify([1, 2, 3]))).toEqual([1, 2, 3]);
    // Escapes are decoded: \n in code, and \u escapes of non-Latin text.
    expect(parseJsonObjectOrList(JSON.stringify({ content: "a\nb" }))).toEqual({ content: "a\nb" });
    expect(parseJsonObjectOrList('{"summary": "\\u6a21\\u578b"}')).toEqual({ summary: "模型" });
  });

  it("decodes double-encoded JSON once more, and no further", () => {
    expect(parseJsonObjectOrList(JSON.stringify(JSON.stringify(RECORD)))).toEqual(RECORD);
    expect(parseJsonObjectOrList(JSON.stringify(JSON.stringify(JSON.stringify(RECORD))))).toBeUndefined();
  });

  it("leaves text that is not an object or a list alone", () => {
    for (const text of ["[sic] the run failed", "{not json", '"just a quote"', "42", "true", "null", "", "hello {}", '"42"']) {
      expect(parseJsonObjectOrList(text), text).toBeUndefined();
    }
  });
});

describe("formatJsonToRead", () => {
  it("indents as JSON.stringify does when no string holds a newline or a quote", () => {
    for (const value of [RECORD, [], {}, [1, [2, []], { a: null, b: true }], "x", 3, null]) {
      expect(formatJsonToRead(value)).toBe(JSON.stringify(value, null, 2));
    }
  });

  it("writes a string's lines as lines, indented past the line it starts on, and escapes the rest", () => {
    const value = { path: "train.py", content: 'import numpy\nprint("hi")', nested: [{ log: "a\nb" }] };
    expect(formatJsonToRead(value)).toBe([
      "{",
      '  "path": "train.py",',
      '  "content": "import numpy',
      '    print(\\"hi\\")",',
      '  "nested": [',
      "    {",
      '      "log": "a',
      '        b"',
      "    }",
      "  ]",
      "}",
    ].join("\n"));
  });
});
