// LaTeX math in a message's text, drawn as native MathML with Temml.
//
// Models write math with four delimiters: `\(...\)` and `$...$` inside a line, and `\[...\]` and
// `$$...$$` set apart. A judge reads the text as written, and cites it by line, so the lines keep
// their numbers here:
// - Display math is a run of whole lines, from a line that starts with `\[` or `$$` to the line
//   that ends with `\]` or `$$`. It is drawn as one formula in place of those lines.
// - Inline math is drawn in its line. A line that a citation picks is drawn as written, so the
//   anchored part of it can be marked (`markedLines` in messages.tsx).
//
// A dollar sign is math only in a pair that reads as math: no space after the opening `$`, none
// before the closing `$`, and no digit after it. So "$20 and $30" stays text. Math inside a code
// span (`` `...` ``) stays text. LaTeX that Temml cannot read is shown as written.

import temml from "temml";

/** A piece of a line: text as written, or inline math (`tex` is what is inside the delimiters). */
export type LinePiece = { readonly kind: "text"; readonly text: string } | { readonly kind: "math"; readonly tex: string; readonly raw: string };

// Inline math: `\(...\)`, or `$...$` that reads as math. `$$` is never inline math here.
const INLINE_MATH = /\\\((.+?)\\\)|(?<![\\$])\$(?![\s$])([^$\n]*?[^\s\\$])\$(?![\d$])/g;
const CODE_SPAN = /`[^`\n]*`/g;

/** A line cut into text and inline math, in order. Code spans are never cut. */
export function inlineMathPieces(line: string): LinePiece[] {
  const pieces: LinePiece[] = [];
  const pushText = (text: string) => {
    if (text === "") return;
    const last = pieces.at(-1);
    if (last?.kind === "text") pieces[pieces.length - 1] = { kind: "text", text: last.text + text };
    else pieces.push({ kind: "text", text });
  };
  let at = 0;
  // The parts of the line outside code spans are searched for math. A code span is kept as text.
  const spans = [...line.matchAll(CODE_SPAN)].map((match) => [match.index, match.index + match[0].length] as const);
  const searchable: [number, number][] = [];
  let from = 0;
  for (const [start, end] of spans) {
    searchable.push([from, start]);
    from = end;
  }
  searchable.push([from, line.length]);
  for (const [start, end] of searchable) {
    for (const match of line.slice(start, end).matchAll(INLINE_MATH)) {
      const matchStart = start + match.index;
      pushText(line.slice(at, matchStart));
      pieces.push({ kind: "math", tex: match[1] ?? match[2]!, raw: match[0] });
      at = matchStart + match[0].length;
    }
  }
  pushText(line.slice(at));
  return pieces;
}

const DISPLAY_OPENERS = [["\\[", "\\]"], ["$$", "$$"]] as const;

/** Where display math starts and ends in `lines`: the index of the opening line and of the
 *  closing line, and the TeX between the delimiters, or null when `lines[index]` opens none. A
 *  block opens on a line that starts with `\[` or `$$` (after spaces) and closes on the first line
 *  from there that ends with the matching delimiter. A block that never closes is not math. */
export function displayMathAt(lines: readonly string[], index: number): { readonly last: number; readonly tex: string } | null {
  const first = lines[index]!.trim();
  for (const [open, close] of DISPLAY_OPENERS) {
    if (!first.startsWith(open)) continue;
    const rest = first.slice(open.length);
    // Opened and closed on one line, such as `\[ x^2 \]` or `$$x$$`.
    if (rest.trimEnd().endsWith(close) && rest.trim().length > close.length) {
      const tex = rest.trimEnd().slice(0, -close.length);
      if (tex.trim() !== "") return { last: index, tex };
    }
    for (let last = index + 1; last < lines.length; last++) {
      const line = lines[last]!.trimEnd();
      if (line.endsWith(close)) {
        const body = [rest, ...lines.slice(index + 1, last), line.slice(0, -close.length)].join("\n");
        return body.trim() === "" ? null : { last, tex: body };
      }
    }
  }
  return null;
}

/** Whether `text` holds math that `inlineMathPieces` or `displayMathAt` would draw. */
export function hasMath(text: string): boolean {
  const lines = text.split("\n");
  return lines.some((line, index) => displayMathAt(lines, index) !== null || inlineMathPieces(line).some((piece) => piece.kind === "math"));
}

const rendered = new Map<string, string | null>();

/** `tex` as MathML, or null when Temml cannot read it. Temml escapes text, and `trust: false`
 *  turns off commands such as `\href` that could link or run anything. Results are cached. */
export function mathMarkup(tex: string, display: boolean): string | null {
  const key = `${display ? "D" : "I"}${tex}`;
  let markup = rendered.get(key);
  if (markup === undefined) {
    const output = temml.renderToString(tex, { displayMode: display, throwOnError: false, trust: false });
    markup = output.includes("temml-error") ? null : output;
    if (rendered.size > 2000) rendered.clear();
    rendered.set(key, markup);
  }
  return markup;
}
