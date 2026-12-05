// Syntax highlighting for the tree's multi-line strings, with Shiki's small build: `shiki/core`,
// the JavaScript regex engine (no WebAssembly), six languages, and GitHub's light and dark themes.
//
// `fxtr-view-behaviors` has the same setup (`highlight.ts` there), for the views a project's
// bundle carries. This package is the shell's, and the two can't share a module: a shell loads a
// project's bundle only at exactly its own view API version, so moving Shiki into `fxtr-view` would
// change that contract. Keep the languages, themes and path rules of the two in step by hand.

import { createHighlighterCoreSync, type HighlighterCore } from "shiki/core";
import { createJavaScriptRegexEngine } from "shiki/engine/javascript";
import diff from "shiki/langs/diff.mjs";
import json from "shiki/langs/json.mjs";
import python from "shiki/langs/python.mjs";
import shellscript from "shiki/langs/shellscript.mjs";
import typescript from "shiki/langs/typescript.mjs";
import yaml from "shiki/langs/yaml.mjs";
import githubDark from "shiki/themes/github-dark.mjs";
import githubLight from "shiki/themes/github-light.mjs";
import { isDataMap, type DataMap } from "fxtr-view";

/** The languages the tree highlights. */
export type Language = "python" | "shellscript" | "json" | "diff" | "typescript" | "yaml";

/** One piece of a highlighted line: its text, and its colour in each theme as the CSS variables
 *  `--shiki-light` and `--shiki-dark` (empty when it has no colour of its own). The `syntaxToken`
 *  class picks one with `light-dark()`. */
export type SyntaxToken = { readonly content: string; readonly style: Readonly<Record<string, string>> };

let highlighter: HighlighterCore | null = null;

/** Shiki's highlighter, made once, the first time it is needed. Its regex engine is strict. */
function shiki(): HighlighterCore {
  highlighter ??= createHighlighterCoreSync({
    themes: [githubLight, githubDark],
    langs: [diff, json, python, shellscript, typescript, yaml],
    engine: createJavaScriptRegexEngine(),
  });
  return highlighter;
}

/** The tokens of each line of `text`, split on `"\n"`, or null when Shiki's lines do not match
 *  those lines, so the caller shows the text plain. */
export function highlightLines(text: string, language: Language): SyntaxToken[][] | null {
  const { tokens } = shiki().codeToTokens(text, {
    lang: language,
    themes: { light: "github-light", dark: "github-dark" },
    defaultColor: false,
  });
  const lines = text.split("\n");
  if (tokens.length !== lines.length) return null;
  const highlighted = tokens.map((line) => line.map((token) => ({
    content: token.content,
    style: Object.fromEntries(Object.entries(token.htmlStyle ?? {}).filter(([key]) => key === "--shiki-light" || key === "--shiki-dark")),
  })));
  return highlighted.every((line, index) => line.map((token) => token.content).join("") === lines[index]) ? highlighted : null;
}

/** File extensions, by the language each one names. */
const EXTENSIONS: Readonly<Record<string, Language>> = {
  py: "python", sh: "shellscript", bash: "shellscript", zsh: "shellscript", json: "json", jsonc: "json",
  diff: "diff", patch: "diff", ts: "typescript", tsx: "typescript", js: "typescript", jsx: "typescript", mjs: "typescript",
  yaml: "yaml", yml: "yaml",
};
/** The language a file path's extension names (`train.py`), or null. */
export function languageOfFileExtension(path: string): Language | null {
  const extension = /\.([A-Za-z0-9]+)$/.exec(path.trim())?.[1];
  return extension === undefined ? null : EXTENSIONS[extension.toLowerCase()] ?? null;
}

/** Keys whose string is a file's text, such as a file a tool writes. Its language is the
 *  language of a file path beside it. */
const FILE_TEXT_KEYS = new Set(["content", "contents", "file_text", "new_string", "old_string", "new_str", "old_str", "text", "code"]);
/** Keys that hold a file's path. */
const PATH_KEYS = ["path", "file_path", "filename", "file", "target_file"];

/** The language of a file's text, from the file path beside it in the same object, or null:
 *  `"content"` beside `"path": "train.py"` is Python. Only a key that holds a file's text counts
 *  (`content`, `new_string`, ...), so a `"notes"` beside the path is not taken for Python.
 *
 *  Args:
 *    key: The key that holds the string.
 *    parent: The object that holds the string, or null for an item of a list. */
export function languageOfSiblingPath(key: string, parent: DataMap | null): Language | null {
  if (!FILE_TEXT_KEYS.has(key) || parent === null || !isDataMap(parent)) return null;
  for (const pathKey of PATH_KEYS) {
    const path = parent[pathKey];
    if (typeof path === "string") return languageOfFileExtension(path);
  }
  return null;
}
