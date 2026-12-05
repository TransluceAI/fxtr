// A collapsible tree over any decoded data value. Maps show `key: value` rows, lists show indexed
// rows, scalars render by type, bytes as a hex prefix, and every EntityID leaf is an inline
// EntityLink. The root's rows are listed as they are, with no toggle and no indent (a panel is the
// root's container); every subtree below collapses. Subtrees start open, and the ones collapsed
// are kept in a JSON record keyed by path, in the storage atom the caller hands down (a panel's
// storage, or a slot carved off one). A collapsed subtree stays in the DOM, hidden until the
// browser's find matches text in it (`Branch`).

import { Fragment, createContext, useContext, useEffect, useLayoutEffect, useMemo, useRef } from "react";
import { useAtom, type PrimitiveAtom } from "jotai";
import { EntityLink, isDataMap, isEntityID, type DataMap, type DataValue } from "fxtr-view";
import { parseJsonObjectOrList } from "fxtr-view-kit/json_text";
import styles from "./cbor_tree.module.css";
import { highlightLines, languageOfSiblingPath, type Language } from "./highlight";

/** Collapsed subtrees by path (`"a/0/b"`). Absent means open. */
export type CollapsedPaths = { readonly [path: string]: true };

/** Whether the tree's entity links say where they sit (their path from the tree's root, which is
 *  the value the view was handed); set by the tree's root for its leaves. */
const LinkPathsContext = createContext(false);

export function DataTree({
  value,
  collapsed,
  linkPaths = false,
}: {
  value: DataValue;
  collapsed: PrimitiveAtom<CollapsedPaths>;
  /** Give each entity link its path from `value`, for a tree whose root is the value its view was
   *  handed (`EntityLink`'s `at`). */
  linkPaths?: boolean;
}) {
  return (
    <LinkPathsContext.Provider value={linkPaths}>
      <TreeNode value={value} path="" collapsed={collapsed} />
    </LinkPathsContext.Provider>
  );
}

/** A value that is not a list or a map, rendered by its type: an entity link, null, a number or
 *  bool, a string between quotes, or bytes as their length and a hex prefix. A string is shown as
 *  its own text, with real line breaks: it is not escaped, so JSON in it reads as JSON. (A tree
 *  shows a string that is JSON as a tree of its own: `TreeNode`.) */
export function ScalarValue({ value, path }: { value: DataValue; path?: string }) {
  const linkPaths = useContext(LinkPathsContext);
  if (isEntityID(value))
    return <EntityLink id={value} {...(linkPaths && path !== undefined ? { at: { path: path === "" ? [] : path.split("/") } } : {})} />;
  if (value === null) return <span className={styles.null}>null</span>;
  switch (typeof value) {
    case "boolean":
    case "number":
    case "bigint":
      return <span className={styles.num}>{String(value)}</span>;
    case "string":
      return <span className={styles.str}>"{value}"</span>;
  }
  if (value instanceof Uint8Array) {
    return (
      <span className={styles.bytes}>
        bytes[{value.length}] {hexPrefix(value)}
      </span>
    );
  }
  throw new Error(`ScalarValue: not a scalar: ${Object.prototype.toString.call(value)}`);
}

/** The path of the child `key` under `path`. */
export function childPath(path: string, key: string): string {
  return path === "" ? key : `${path}/${key}`;
}

function TreeNode({ value, path, collapsed, field = null, parent = null }: {
  value: DataValue;
  path: string;
  collapsed: PrimitiveAtom<CollapsedPaths>;
  /** The key that holds `value` in `parent`, or null at the root or in a list. */
  field?: string | null;
  /** The map that holds `value`, or null at the root or in a list. */
  parent?: DataMap | null;
}) {
  if (typeof value === "string") return <StringNode value={value} path={path} collapsed={collapsed} field={field} parent={parent} />;
  if (!Array.isArray(value) && !isDataMap(value)) return <ScalarValue value={value} path={path} />;
  const entries: readonly (readonly [string, DataValue])[] = Array.isArray(value)
    ? value.map((v, i) => [String(i), v] as const)
    : Object.entries(value);
  const isList = Array.isArray(value);
  return (
    <Container path={path} collapsed={collapsed} isList={isList} summary={isList ? `[${entries.length}]` : `{${entries.length}}`}>
      {entries.map(([k, v]) => (
        <li key={k}>
          <span className={styles.key}>{k}</span>
          <TreeNode value={v} path={childPath(path, k)} collapsed={collapsed}
            field={isList ? null : k} parent={isList ? null : (value as DataMap)} />
        </li>
      ))}
    </Container>
  );
}

/** A string in a tree. A string that holds a JSON object or list (`parseJsonObjectOrList`) is shown as a
 *  tree of that value, after a `JSON` tag, so a model's JSON answer reads as data, not as one
 *  escaped line. The parsed tree's paths sit under `json`, so its collapsed subtrees are kept
 *  apart from the tree around it. A file's text of several lines, beside a path that names its
 *  language (`languageOfSiblingPath`), is highlighted (`HighlightedString`). Any other string is a
 *  `ScalarValue`. */
function StringNode({ value, path, collapsed, field, parent }: {
  value: string;
  path: string;
  collapsed: PrimitiveAtom<CollapsedPaths>;
  field: string | null;
  parent: DataMap | null;
}) {
  const parsed = useMemo(() => parseJsonObjectOrList(value), [value]);
  if (parsed === undefined) {
    const language = value.includes("\n") && field !== null ? languageOfSiblingPath(field, parent) : null;
    return language === null ? <ScalarValue value={value} path={path} /> : <HighlightedString value={value} language={language} />;
  }
  return (
    <>
      <span className={styles.jsonBadge} title="A string that holds JSON, shown as the JSON">JSON</span>
      <TreeNode value={parsed} path={childPath(path, "json")} collapsed={collapsed} />
    </>
  );
}

/** A string of several lines, between quotes, each piece of it in its colour (`highlightLines`).
 *  Plain, as a `ScalarValue` shows it, when Shiki's lines do not match the string's. */
function HighlightedString({ value, language }: { value: string; language: Language }) {
  const lines = useMemo(() => highlightLines(value, language), [value, language]);
  if (lines === null) return <ScalarValue value={value} />;
  return (
    <span className={styles.str}>
      "
      {lines.map((line, index) => (
        <Fragment key={index}>
          {index > 0 && "\n"}
          {line.map((token, at) => Object.keys(token.style).length > 0
            ? <span className={styles.syntaxToken} style={token.style} key={at}>{token.content}</span>
            : token.content)}
        </Fragment>
      ))}
      "
    </span>
  );
}

/** A map's or list's rows: at the root (path `""`) a plain list with the `root` class
 *  (styled without an indent), below it a `Branch` that collapses. */
export function Container({
  path,
  collapsed,
  isList,
  summary,
  children,
}: {
  path: string;
  collapsed: PrimitiveAtom<CollapsedPaths>;
  isList: boolean;
  summary: string;
  children: React.ReactNode;
}) {
  const kind = isList ? styles.list : styles.map;
  if (path === "") return <ul className={`${kind} ${styles.root}`}>{children}</ul>;
  return (
    <Branch path={path} collapsed={collapsed} summary={summary}>
      <ul className={kind}>{children}</ul>
    </Branch>
  );
}

/**
 * A collapsible container: its toggle (showing `summary`) and its children. It is collapsed when
 * `path` has an entry in `collapsed`.
 *
 * Once its children have been drawn, a collapsed container keeps them in the DOM, in an element
 * with `hidden="until-found"`. So the browser's own find (Cmd+F) searches them. When find matches
 * text in them, the browser fires `beforematch` and shows them, and this component removes `path`
 * from `collapsed`. React 18 renders `hidden` as true or false and does not know `beforematch`, so
 * a ref sets both. A container that is collapsed when it mounts draws no children until it opens,
 * so a collapsed branch costs nothing until the reader opens it, and find does not search it.
 */
export function Branch({
  path,
  collapsed,
  summary,
  children,
}: {
  path: string;
  collapsed: PrimitiveAtom<CollapsedPaths>;
  summary: string;
  children: React.ReactNode;
}) {
  const [paths, setPaths] = useAtom(collapsed);
  const isCollapsed = paths[path] === true;
  const toggle = () =>
    setPaths((prev) => {
      if (prev[path] === true) {
        const { [path]: _dropped, ...rest } = prev;
        return rest;
      }
      return { ...prev, [path]: true };
    });
  const body = useRef<HTMLDivElement>(null);
  /** Whether the children have been drawn: once drawn, they stay mounted. */
  const drawn = useRef(!isCollapsed);
  if (!isCollapsed) drawn.current = true;
  // Before paint, so collapsed children are never shown.
  useLayoutEffect(() => {
    if (isCollapsed) body.current?.setAttribute("hidden", "until-found");
    else body.current?.removeAttribute("hidden");
  }, [isCollapsed]);
  useEffect(() => {
    const element = body.current;
    if (element === null) return;
    const open = () =>
      setPaths((prev) => {
        if (prev[path] !== true) return prev;
        const { [path]: _dropped, ...rest } = prev;
        return rest;
      });
    element.addEventListener("beforematch", open);
    return () => element.removeEventListener("beforematch", open);
  }, [path, setPaths]);
  // PERF: children collapsed after they were drawn stay mounted, so the browser's find can search
  // them. They keep their DOM, but the browser skips their layout and paint (`hidden="until-found"`
  // applies `content-visibility: hidden`). Measured in the dev viewer on a 466-entry list that draws
  // about 24,000 elements, collapsed: a full layout of the page takes about 40 ms, against 34 ms
  // with the children unmounted, and the panel keeps 34,000 elements against 10,000. Expanding the
  // list takes about 130 ms, against 245 ms when it mounts them. Drawing the children of a branch
  // that is collapsed at mount would make the tree cost as much as an open one: the test "draws
  // nothing, and loads no linked entity, for a branch collapsed at mount" checks that it does not.
  return (
    <span>
      <button type="button" className={styles.toggle} onClick={toggle} aria-expanded={!isCollapsed}>
        {isCollapsed ? "▸" : "▾"} {summary}
      </button>
      {/* A <div>, a block: find cannot show an inline or `display: contents` element. It has no
          `display` of its own, so a browser without `until-found` hides it as plain `hidden`. */}
      <div ref={body}>{drawn.current ? children : null}</div>
    </span>
  );
}

function hexPrefix(bytes: Uint8Array, limit = 16): string {
  const shown = Array.from(bytes.slice(0, limit))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  return bytes.length > limit ? `${shown}…` : shown;
}
