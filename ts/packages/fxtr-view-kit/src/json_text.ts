// Whether a string is JSON, for renderers that show strings: a model or a tool often returns JSON
// as one string with no newlines, and a renderer that knows it is JSON can show it indented.

import { isDataMap, type DataMap, type DataValue } from "fxtr-view";

/** The text starts an object or a list. */
const OBJECT_OR_LIST = /^\s*[[{]/;
/** The text starts an object, a list, or a JSON string (which may hold JSON again). */
const OBJECT_LIST_OR_STRING = /^\s*[[{"]/;

/** `text` parsed as JSON when its first character allows it, else `undefined`. */
function parseIfShaped(text: string, shape: RegExp): unknown {
  if (!shape.test(text)) return undefined;
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

/** The object or list that `text` holds as JSON, or `undefined` when it holds none.
 *
 *  - Only text that starts with `{`, `[` or `"` (after spaces) is parsed, so prose, a number and
 *    a bare word are never JSON here.
 *  - Text that is a JSON string is decoded once more. This reads double-encoded JSON, such as
 *    `"{\"id\": 1}"`, which a model writes when a field of its answer holds JSON.
 *  - A result that is not an object or a list is `undefined`: `"42"` and `"\"hi\""` are not shown
 *    as JSON.
 *
 *  Large integers lose precision, as `JSON.parse` reads them as numbers. */
export function parseJsonObjectOrList(text: string): DataMap | readonly DataValue[] | undefined {
  // PERF: a renderer calls this for each string it shows, so it checks the first character before
  // it parses. Parsing 1,536 floats (14 KB, an embedding) takes about 0.05 ms, measured with
  // `JSON.parse` in Node on an M-series Mac; callers memoize the result.
  let value = parseIfShaped(text, OBJECT_LIST_OR_STRING);
  if (typeof value === "string") value = parseIfShaped(value, OBJECT_OR_LIST);
  return Array.isArray(value) || isDataMap(value) ? (value as DataMap | readonly DataValue[]) : undefined;
}

/** `value` as indented JSON to read, two spaces a level, as `JSON.stringify(value, null, 2)` writes
 *  it, with one difference: a newline in a string starts a new line, indented two spaces past the
 *  line the string starts on. So code or a log inside JSON reads as lines, not as one line of
 *  `\n`. Everything else in a string is escaped as JSON escapes it (`\"`, `\\`, `\t`), so a
 *  JSON highlighter reads every string to its end.
 *
 *  The result is for reading, not for parsing: a string with a newline is not valid JSON. */
export function formatJsonToRead(value: DataValue, indent = ""): string {
  if (typeof value === "string") {
    return `"${value.split("\n").map((line) => JSON.stringify(line).slice(1, -1)).join(`\n${indent}  `)}"`;
  }
  if (value === null || typeof value !== "object") return String(value);
  const inner = `${indent}  `;
  if (Array.isArray(value)) {
    if (value.length === 0) return "[]";
    return `[\n${value.map((item) => inner + formatJsonToRead(item, inner)).join(",\n")}\n${indent}]`;
  }
  if (isDataMap(value)) {
    const entries = Object.entries(value);
    if (entries.length === 0) return "{}";
    return `{\n${entries.map(([key, item]) => `${inner}${JSON.stringify(key)}: ${formatJsonToRead(item, inner)}`).join(",\n")}\n${indent}}`;
  }
  return String(value);
}
