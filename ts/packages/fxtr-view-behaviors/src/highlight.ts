// Syntax highlighting for the code and JSON the conversation and text views show, with Shiki's
// small build: `shiki/core`, the JavaScript regex engine (no WebAssembly), six languages, and
// GitHub's light and dark themes. Every grammar and theme is bundled; nothing is fetched.
//
// A text is highlighted only when its language is known from what the run says: a fence's info
// string, a file path, or the tool and argument it is (`languageOfFence`, `languageOfFileExtension`,
// `languageOfArgument`). A language is never guessed.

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

/** The languages the viewer highlights. */
export type Language = "python" | "shellscript" | "json" | "diff" | "typescript" | "yaml";

/** One piece of a highlighted line: its text, and its style. The style sets two CSS variables,
 *  `--shiki-light` and `--shiki-dark`, the piece's colour in each theme. A span with the `syntaxToken`
 *  class picks one with `light-dark()` (`behaviors.module.css`), so it follows the page's colour
 *  scheme. A piece with no colour of its own has an empty style. */
export type SyntaxToken = { readonly content: string; readonly style: Readonly<Record<string, string>> };

let highlighter: HighlighterCore | null = null;

/** Shiki's highlighter, made the first time it is needed. Making it compiles the grammars, so it
 *  is made once. The regex engine is strict: a grammar it cannot convert throws here, and tests
 *  catch that, rather than a page highlighting wrongly. */
function shiki(): HighlighterCore {
  highlighter ??= createHighlighterCoreSync({
    themes: [githubLight, githubDark],
    langs: [diff, json, python, shellscript, typescript, yaml],
    engine: createJavaScriptRegexEngine(),
  });
  return highlighter;
}

/** The colour variables of a token's style (`--shiki-light`, `--shiki-dark`). Font styles are
 *  left out: the GitHub themes use them rarely, and `light-dark()` takes only colours. */
function colourVariables(style: Readonly<Record<string, string>> | undefined): Record<string, string> {
  return Object.fromEntries(Object.entries(style ?? {}).filter(([key]) => key === "--shiki-light" || key === "--shiki-dark"));
}

/** The tokens of each line of `text`, split on `"\n"` as `textLines` splits it, or null when
 *  Shiki's lines do not match those lines, so the caller shows the text plain. */
export function highlightLines(text: string, language: Language): SyntaxToken[][] | null {
  const { tokens } = shiki().codeToTokens(text, {
    lang: language,
    themes: { light: "github-light", dark: "github-dark" },
    defaultColor: false,
  });
  const lines = text.split("\n");
  if (tokens.length !== lines.length) return null;
  const highlighted = tokens.map((line) => line.map((token) => ({ content: token.content, style: colourVariables(token.htmlStyle) })));
  return highlighted.every((line, index) => line.map((token) => token.content).join("") === lines[index]) ? highlighted : null;
}

/** Fence info strings and file extensions, by the language each one names. */
const NAMES: Readonly<Record<string, Language>> = {
  python: "python", py: "python",
  shellscript: "shellscript", shell: "shellscript", sh: "shellscript", bash: "shellscript", zsh: "shellscript", console: "shellscript",
  json: "json", jsonc: "json",
  diff: "diff", patch: "diff",
  typescript: "typescript", ts: "typescript", tsx: "typescript", javascript: "typescript", js: "typescript", jsx: "typescript", mjs: "typescript",
  yaml: "yaml", yml: "yaml",
};

/** The language a fenced block's info string names (```` ```python ````), or null. */
export function languageOfFence(info: string): Language | null {
  return NAMES[info.trim().split(/\s+/)[0]!.toLowerCase()] ?? null;
}

/** The language a file path's extension names (`train.py`), or null. */
export function languageOfFileExtension(path: string): Language | null {
  const extension = /\.([A-Za-z0-9]+)$/.exec(path.trim())?.[1];
  return extension === undefined ? null : NAMES[extension.toLowerCase()] ?? null;
}

/** Argument names that hold a shell command, in a tool whose name says it runs a shell. */
const COMMAND_KEYS = new Set(["command", "cmd", "script"]);
const SHELL_TOOL = /bash|shell|terminal|exec|run_command|^sh$/i;

/** The language of a tool call's argument, from the tool and the argument, or null:
 *  - A `command`, `cmd` or `script` of a tool whose name says it runs a shell (`bash`,
 *    `run_shell`, `exec`) is shell.
 *  - A `code` of a tool named `python` is Python.
 *  - A `patch` or `diff` is a diff.
 *  - A file's text has the language of the path beside it (`languageOfSiblingPath`).
 *
 *  Args:
 *    tool: The tool's name.
 *    key: The argument's own key: the last step of its path.
 *    parent: The object that holds the argument, to find a path beside it. */
export function languageOfArgument(tool: string, key: string, parent: DataMap | null): Language | null {
  if (COMMAND_KEYS.has(key) && SHELL_TOOL.test(tool)) return "shellscript";
  if (key === "code" && /python/i.test(tool)) return "python";
  if (key === "patch" || key === "diff") return "diff";
  return languageOfSiblingPath(key, parent);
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
